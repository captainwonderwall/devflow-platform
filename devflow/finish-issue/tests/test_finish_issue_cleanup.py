"""Tests for the merged-worktree picker and the ticket-closing step."""
import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
import importlib.util
from pathlib import Path

from devflow_sdk.domain.workspace import Workspace
from devflow_sdk.worktree_state import WorktreeEntry

_HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_HERE, ".."))

_spec = importlib.util.spec_from_file_location(
    "finish_issue_cleanup", os.path.join(_HERE, "..", "finish-issue.py")
)
finish_issue = importlib.util.module_from_spec(_spec)
sys.modules["finish_issue_cleanup"] = finish_issue
_spec.loader.exec_module(finish_issue)

MERGED = finish_issue.MERGED
NOT_MERGED = finish_issue.NOT_MERGED
UNKNOWN = finish_issue.UNKNOWN
WorktreeStatus = finish_issue.WorktreeStatus
FinishedIssue = finish_issue.FinishedIssue
FinishIssueConfig = finish_issue.FinishIssueConfig


def _completed(returncode=0, stdout="", stderr=""):
    return unittest.mock.MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class TestComputeWorktreeStatuses(unittest.TestCase):
    def _entries(self, *ids):
        return [WorktreeEntry(path=f"/repos/{i}", ticket_id=i, source="github") for i in ids]

    def _run(self, entries, merged_by_path, dirty_by_path=None, common_dir=None, timeout=5):
        dirty_by_path = dirty_by_path or {}

        def fake_is_merged(path, branch, main_branch):
            value = merged_by_path[path]
            if isinstance(value, BaseException):
                raise value
            return value

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_safe_common_dir",
                side_effect=common_dir or (lambda p: "/repos/.git")))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_branch_at",
                side_effect=lambda p: f"feat/{os.path.basename(p)}"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_main_branch_for",
                return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged",
                side_effect=fake_is_merged))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty",
                side_effect=lambda p: dirty_by_path.get(p, False)))
            return finish_issue.compute_worktree_statuses(entries, worktrees=[], timeout=timeout)

    def test_merged_and_not_merged(self):
        entries = self._entries("a", "b")
        result = self._run(entries, {"/repos/a": True, "/repos/b": False})
        self.assertEqual(result["/repos/a"].merged, MERGED)
        self.assertEqual(result["/repos/b"].merged, NOT_MERGED)

    def test_dirty_flag_reported(self):
        entries = self._entries("a")
        result = self._run(entries, {"/repos/a": True}, dirty_by_path={"/repos/a": True})
        self.assertTrue(result["/repos/a"].dirty)

    def test_sys_exit_inside_is_merged_becomes_unknown(self):
        entries = self._entries("a")
        result = self._run(entries, {"/repos/a": SystemExit(1)})
        self.assertEqual(result["/repos/a"].merged, UNKNOWN)

    def test_missing_branch_is_unknown(self):
        entries = self._entries("a")
        with unittest.mock.patch.object(finish_issue, "_safe_common_dir", return_value=None), \
             unittest.mock.patch.object(finish_issue, "_branch_at", return_value=None), \
             unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False), \
             unittest.mock.patch.object(finish_issue, "is_merged") as mock_merged:
            result = finish_issue.compute_worktree_statuses(entries, worktrees=[], timeout=5)
        self.assertEqual(result["/repos/a"].merged, UNKNOWN)
        mock_merged.assert_not_called()

    def test_timeout_reports_unknown(self):
        entries = self._entries("slow")
        release = threading.Event()

        def slow_is_merged(path, branch, main_branch):
            release.wait(5)
            return True

        with unittest.mock.patch.object(finish_issue, "_safe_common_dir", return_value=None), \
             unittest.mock.patch.object(finish_issue, "_branch_at", return_value="feat/slow"), \
             unittest.mock.patch.object(finish_issue, "_main_branch_for", return_value="main"), \
             unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False), \
             unittest.mock.patch.object(finish_issue, "is_merged", side_effect=slow_is_merged):
            result = finish_issue.compute_worktree_statuses(entries, worktrees=[], timeout=0.1)
            release.set()
        self.assertEqual(result["/repos/slow"].merged, UNKNOWN)

    def test_same_repo_checks_run_sequentially(self):
        entries = self._entries("a", "b", "c")
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def tracking_is_merged(path, branch, main_branch):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            threading.Event().wait(0.02)
            with lock:
                active["now"] -= 1
            return True

        with unittest.mock.patch.object(finish_issue, "_safe_common_dir", return_value="/repos/.git"), \
             unittest.mock.patch.object(finish_issue, "_branch_at", return_value="feat/x"), \
             unittest.mock.patch.object(finish_issue, "_main_branch_for", return_value="main"), \
             unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False), \
             unittest.mock.patch.object(finish_issue, "is_merged", side_effect=tracking_is_merged):
            finish_issue.compute_worktree_statuses(entries, worktrees=[], timeout=5)
        self.assertEqual(active["max"], 1)


class TestWorktreePicker(unittest.TestCase):
    def test_labels_and_preselection(self):
        entries = [
            WorktreeEntry(path="/repos/a", ticket_id="VDP-1", source="jira"),
            WorktreeEntry(path="/repos/b", ticket_id="42", source="github"),
            WorktreeEntry(path="/repos/c", ticket_id="43", source="github"),
        ]
        statuses = {
            "/repos/a": WorktreeStatus(merged=MERGED, dirty=True),
            "/repos/b": WorktreeStatus(merged=NOT_MERGED),
            "/repos/c": WorktreeStatus(merged=UNKNOWN),
        }
        with unittest.mock.patch.object(finish_issue, "checkbox",
                                        return_value=["/repos/a", "/repos/b"]) as mock_cb:
            chosen = finish_issue.prompt_worktree_selection(entries, statuses)

        self.assertEqual([e.ticket_id for e in chosen], ["VDP-1", "42"])
        choices = mock_cb.call_args[0][1]
        self.assertEqual([c.checked for c in choices], [True, False, False])
        self.assertIn("merged, can be removed", choices[0].title)
        self.assertIn("uncommitted changes", choices[0].title)
        self.assertIn("not merged", choices[1].title)
        self.assertIn("unknown", choices[2].title)

    def test_cancel_returns_none(self):
        entries = [WorktreeEntry(path="/repos/a", ticket_id="1", source="github")]
        with unittest.mock.patch.object(finish_issue, "checkbox", return_value=None):
            self.assertIsNone(finish_issue.prompt_worktree_selection(
                entries, {"/repos/a": WorktreeStatus()}))


class TestParseGithubRepo(unittest.TestCase):
    def test_github_com(self):
        self.assertEqual(
            finish_issue.parse_github_repo("https://github.com/acme/widgets/issues/12"),
            "acme/widgets")

    def test_enterprise_host_keeps_host(self):
        self.assertEqual(
            finish_issue.parse_github_repo("https://ghe.example.com/acme/widgets/issues/12"),
            "ghe.example.com/acme/widgets")

    def test_empty_or_malformed(self):
        self.assertIsNone(finish_issue.parse_github_repo(None))
        self.assertIsNone(finish_issue.parse_github_repo(""))
        self.assertIsNone(finish_issue.parse_github_repo("not a url"))
        self.assertIsNone(finish_issue.parse_github_repo("https://github.com/acme"))


class TestCloseJiraTicket(unittest.TestCase):
    def _run(self, result=None, side_effect=None):
        with unittest.mock.patch.object(finish_issue.subprocess, "run",
                                        return_value=result, side_effect=side_effect) as mock_run:
            err = finish_issue.close_jira_ticket("VDP-1", "Won't Do")
        return err, mock_run

    def test_success(self):
        out = json.dumps({"results": [{"status": "SUCCESS", "id": "VDP-1"}],
                          "totalCount": 1, "successCount": 1})
        err, mock_run = self._run(_completed(stdout=out))
        self.assertIsNone(err)
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[:4], ["acli", "jira", "workitem", "transition"])
        self.assertIn("--yes", cmd)
        self.assertIn("--json", cmd)
        self.assertEqual(cmd[cmd.index("--key") + 1], "VDP-1")
        self.assertEqual(cmd[cmd.index("--status") + 1], "Won't Do")

    def test_failure_reported_even_with_exit_code_zero(self):
        out = json.dumps({"results": [{"status": "FAILURE", "message": "no such status",
                                       "id": "VDP-1"}],
                          "totalCount": 1, "successCount": 0})
        err, _ = self._run(_completed(stdout=out))
        self.assertEqual(err, "no such status")

    def test_non_json_failure_text(self):
        err, _ = self._run(_completed(stdout="✗ Failure: VDP-1 can't be transitioned"))
        self.assertIn("Failure", err)

    def test_nonzero_exit(self):
        err, _ = self._run(_completed(returncode=1, stderr="not authenticated"))
        self.assertEqual(err, "not authenticated")

    def test_not_installed(self):
        err, _ = self._run(side_effect=FileNotFoundError())
        self.assertEqual(err, "acli is not installed")


class TestCloseGithubIssue(unittest.TestCase):
    def test_uses_repo_from_url(self):
        with unittest.mock.patch.object(finish_issue.subprocess, "run",
                                        return_value=_completed()) as mock_run:
            err = finish_issue.close_github_issue(
                "12", "completed", "https://github.com/acme/widgets/issues/12", "/repos/main")
        self.assertIsNone(err)
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd, ["gh", "issue", "close", "12", "--reason", "completed",
                               "-R", "acme/widgets"])
        self.assertIsNone(mock_run.call_args[1]["cwd"])

    def test_falls_back_to_repo_dir(self):
        with unittest.mock.patch.object(finish_issue.subprocess, "run",
                                        return_value=_completed()) as mock_run:
            finish_issue.close_github_issue("12", "not planned", None, "/repos/main")
        cmd = mock_run.call_args[0][0]
        self.assertNotIn("-R", cmd)
        self.assertEqual(cmd[cmd.index("--reason") + 1], "not planned")
        self.assertEqual(mock_run.call_args[1]["cwd"], "/repos/main")

    def test_failure(self):
        with unittest.mock.patch.object(finish_issue.subprocess, "run",
                                        return_value=_completed(returncode=1, stderr="boom")):
            self.assertEqual(finish_issue.close_github_issue("12", "completed"), "boom")

    def test_not_installed(self):
        with unittest.mock.patch.object(finish_issue.subprocess, "run",
                                        side_effect=FileNotFoundError()):
            self.assertEqual(finish_issue.close_github_issue("12", "completed"),
                             "gh is not installed")


class TestCloseTickets(unittest.TestCase):
    def setUp(self):
        self.config = FinishIssueConfig(jira_done_status="Closed", jira_not_done_status="Rejected")

    def _run(self, finished, choices, jira_err=None, gh_err=None):
        with contextlib.ExitStack() as stack:
            mock_select = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "select", side_effect=list(choices)))
            mock_jira = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "close_jira_ticket", return_value=jira_err))
            mock_gh = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "close_github_issue", return_value=gh_err))
            mock_summary = stack.enter_context(unittest.mock.patch.object(
                finish_issue.summary, "add"))
            finish_issue.close_tickets(finished, self.config)
        return mock_select, mock_jira, mock_gh, mock_summary

    def test_skip_closes_nothing(self):
        _, mock_jira, mock_gh, _ = self._run(
            [FinishedIssue("VDP-1", "jira"), FinishedIssue("12", "github")],
            [finish_issue.CLOSE_SKIP, finish_issue.CLOSE_SKIP])
        mock_jira.assert_not_called()
        mock_gh.assert_not_called()

    def test_skip_is_preselected(self):
        mock_select, _, _, _ = self._run([FinishedIssue("VDP-1", "jira")],
                                         [finish_issue.CLOSE_SKIP])
        choices = mock_select.call_args[0][1]
        checked = [c.value for c in choices if c.checked]
        self.assertEqual(checked, [finish_issue.CLOSE_SKIP])
        self.assertTrue(mock_select.call_args[1]["single"])
        self.assertIn("Closed", choices[0].title)
        self.assertIn("Rejected", choices[1].title)

    def test_jira_uses_configured_statuses(self):
        _, mock_jira, _, mock_summary = self._run(
            [FinishedIssue("VDP-1", "jira"), FinishedIssue("VDP-2", "jira")],
            [finish_issue.CLOSE_DONE, finish_issue.CLOSE_NOT_DONE])
        self.assertEqual(mock_jira.call_args_list, [
            unittest.mock.call("VDP-1", "Closed"),
            unittest.mock.call("VDP-2", "Rejected"),
        ])
        mock_summary.assert_any_call("Ticket closed", "VDP-1 (Closed)")

    def test_github_reasons_and_target(self):
        finished = FinishedIssue("12", "github", "https://github.com/a/b/issues/12", "/repos/main")
        _, _, mock_gh, _ = self._run([finished, FinishedIssue("13", "github")],
                                     [finish_issue.CLOSE_DONE, finish_issue.CLOSE_NOT_DONE])
        self.assertEqual(mock_gh.call_args_list, [
            unittest.mock.call("12", "completed", "https://github.com/a/b/issues/12", "/repos/main"),
            unittest.mock.call("13", "not planned", None, None),
        ])

    def test_failure_recorded_and_continues(self):
        _, mock_jira, mock_gh, mock_summary = self._run(
            [FinishedIssue("VDP-1", "jira"), FinishedIssue("12", "github")],
            [finish_issue.CLOSE_DONE, finish_issue.CLOSE_DONE],
            jira_err="Transition 'Closed' not available")
        mock_gh.assert_called_once()
        mock_summary.assert_any_call("Close failed",
                                     "VDP-1 (Transition 'Closed' not available)")

    def test_ctrl_c_stops_remaining(self):
        mock_select, mock_jira, _, _ = self._run(
            [FinishedIssue("VDP-1", "jira"), FinishedIssue("VDP-2", "jira")],
            [None])
        self.assertEqual(mock_select.call_count, 1)
        mock_jira.assert_not_called()


class TestFinishIssueConfig(unittest.TestCase):
    def _load(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
            real_load = finish_issue.load_config
            with unittest.mock.patch.object(finish_issue, "load_config",
                                            side_effect=lambda: real_load(path)):
                return finish_issue.load_finish_issue_config()

    def test_defaults_when_section_missing(self):
        cfg = self._load({"global": {}, "tools": {}})
        self.assertEqual((cfg.jira_done_status, cfg.jira_not_done_status), ("Done", "Won't Do"))

    def test_reads_tool_section(self):
        cfg = self._load({"global": {}, "tools": {"finish-issue": {
            "jira_done_status": "Closed", "jira_not_done_status": "Rejected"}}})
        self.assertEqual((cfg.jira_done_status, cfg.jira_not_done_status), ("Closed", "Rejected"))

    def test_invalid_value_falls_back_to_defaults(self):
        cfg = self._load({"global": {}, "tools": {"finish-issue": {"jira_done_status": ""}}})
        self.assertEqual(cfg.jira_done_status, "Done")

    def test_invalid_json_falls_back_to_defaults(self):
        cfg = self._load("{not json")
        self.assertEqual(cfg.jira_not_done_status, "Won't Do")


class TestMainTicketClosing(unittest.TestCase):
    """End-to-end wiring of main(): which issues reach close_tickets."""

    def _run(self, argv, merged_by_id=None, interactive=True, tracked=None,
             checkbox_return=None, statuses=None, read_context=None):
        merged_by_id = merged_by_id or {}
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]

        def matches(issue_id, source):
            return [Workspace(branch=f"feat/{issue_id}", path=f"/repos/{issue_id}", is_main=False)]

        def fetch(key):
            return {"source": "github", "id": key, "title": f"Issue {key}",
                    "url": f"https://github.com/acme/widgets/issues/{key}"}

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch", side_effect=fetch))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "list_tracked_worktrees",
                return_value=tracked or []))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees",
                return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue",
                side_effect=matches))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch",
                return_value="main"))
            mock_is_merged = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "is_merged",
                side_effect=lambda path, b, m: merged_by_id.get(os.path.basename(path), True)))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell",
                return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree",
                return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "close_intellij_project",
                return_value="not_running"))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "read_issue_context", return_value=read_context))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_repo_dir_for", side_effect=lambda p: "/repos/main"))
            # Unmerged branches: answer the force-delete prompt with Abort.
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "select", return_value=finish_issue.UNMERGED_ABORT))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_stdin_is_interactive", return_value=interactive))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "load_finish_issue_config", return_value=FinishIssueConfig()))
            if statuses is not None:
                stack.enter_context(unittest.mock.patch.object(
                    finish_issue, "compute_worktree_statuses", return_value=statuses))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "checkbox", return_value=checkbox_return))
            mock_close = stack.enter_context(unittest.mock.patch.object(finish_issue, "close_tickets"))
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=_completed()))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_close, mock_is_merged

    def test_only_removed_worktrees_are_offered(self):
        exit_code, mock_close, _ = self._run(["finish-issue", "65", "66"],
                                             merged_by_id={"66": False})
        self.assertEqual(exit_code, 0)
        finished = mock_close.call_args[0][0]
        self.assertEqual([f.issue_id for f in finished], ["65"])
        self.assertEqual(finished[0].issue_url, "https://github.com/acme/widgets/issues/65")

    def test_no_close_flag_skips_step(self):
        _, mock_close, _ = self._run(["finish-issue", "65", "--no-close"])
        mock_close.assert_not_called()

    def test_non_interactive_skips_step(self):
        _, mock_close, _ = self._run(["finish-issue", "65"], interactive=False)
        mock_close.assert_not_called()

    def test_prepare_mode_offers_staged_issue(self):
        with unittest.mock.patch.object(finish_issue, "_persist_worktree_for_shell", return_value=True), \
             unittest.mock.patch.object(finish_issue, "_persist_worktree_path_for_shell", return_value=True), \
             unittest.mock.patch.object(finish_issue, "_clear_force_marker_for_shell", return_value=True):
            _, mock_close, _ = self._run(["finish-issue", "65", "--prepare"])
        self.assertEqual([f.issue_id for f in mock_close.call_args[0][0]], ["65"])

    def test_picker_flow_uses_known_merged_and_context_url(self):
        tracked = [
            WorktreeEntry(path="/repos/65", ticket_id="65", source="github"),
            WorktreeEntry(path="/repos/66", ticket_id="66", source="github"),
        ]
        statuses = {
            "/repos/65": WorktreeStatus(merged=MERGED),
            "/repos/66": WorktreeStatus(merged=NOT_MERGED),
        }
        exit_code, mock_close, mock_is_merged = self._run(
            ["finish-issue"], tracked=tracked, statuses=statuses,
            checkbox_return=["/repos/65"],
            read_context={"id": "65", "source": "github",
                          "url": "https://github.com/acme/widgets/issues/65"})
        self.assertEqual(exit_code, 0)
        # Already confirmed merged by the picker: no second merge check.
        mock_is_merged.assert_not_called()
        finished = mock_close.call_args[0][0]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].issue_url, "https://github.com/acme/widgets/issues/65")
        self.assertIsNone(finished[0].repo_dir)

    def test_github_without_url_falls_back_to_repo_dir(self):
        tracked = [WorktreeEntry(path="/repos/65", ticket_id="65", source="github")]
        _, mock_close, _ = self._run(
            ["finish-issue"], tracked=tracked,
            statuses={"/repos/65": WorktreeStatus(merged=MERGED)},
            checkbox_return=["/repos/65"], read_context=None)
        finished = mock_close.call_args[0][0]
        self.assertIsNone(finished[0].issue_url)
        self.assertEqual(finished[0].repo_dir, "/repos/main")


if __name__ == "__main__":
    unittest.main()
