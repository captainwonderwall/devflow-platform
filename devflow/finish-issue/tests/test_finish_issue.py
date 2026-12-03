import contextlib
import sys
import os
import unittest
import unittest.mock
import importlib.util
from devflow_sdk.domain.workspace import Workspace

_HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_HERE, ".."))        # finish-issue/ dir

_spec = importlib.util.spec_from_file_location(
    "finish_issue", os.path.join(_HERE, "..", "finish-issue.py")
)
finish_issue = importlib.util.module_from_spec(_spec)
sys.modules["finish_issue"] = finish_issue
_spec.loader.exec_module(finish_issue)
_cwd_inside_worktree = finish_issue._cwd_inside_worktree
DIRTY_ABORT = finish_issue.DIRTY_ABORT
DIRTY_DROP = finish_issue.DIRTY_DROP
UNMERGED_ABORT = finish_issue.UNMERGED_ABORT
UNMERGED_FORCE = finish_issue.UNMERGED_FORCE
resolve_dirty_choice = finish_issue.resolve_dirty_choice
resolve_unmerged_choice = finish_issue.resolve_unmerged_choice


def _patch_close_intellij(stack, result="not_running"):
    return stack.enter_context(
        unittest.mock.patch.object(finish_issue, "close_intellij_project", return_value=result)
    )


class TestCwdInsideWorktree(unittest.TestCase):
    def test_cwd_equals_worktree_path(self):
        self.assertTrue(_cwd_inside_worktree("/repos/feat-52", cwd="/repos/feat-52"))

    def test_cwd_nested_inside_worktree_path(self):
        self.assertTrue(_cwd_inside_worktree("/repos/feat-52", cwd="/repos/feat-52/src/pkg"))

    def test_cwd_outside_worktree_path(self):
        self.assertFalse(_cwd_inside_worktree("/repos/feat-52", cwd="/repos/main"))

    def test_cwd_in_sibling_with_shared_prefix_is_not_inside(self):
        # "/repos/feat-52-other" is NOT inside "/repos/feat-52" even though it
        # shares a string prefix; only real path-segment containment counts.
        self.assertFalse(_cwd_inside_worktree("/repos/feat-52", cwd="/repos/feat-52-other"))


class TestResolveDirtyChoice(unittest.TestCase):
    def test_drop_choice_returns_drop(self):
        self.assertEqual(resolve_dirty_choice(DIRTY_DROP), "drop")

    def test_abort_choice_returns_abort(self):
        self.assertEqual(resolve_dirty_choice(DIRTY_ABORT), "abort")

    def test_ctrl_c_none_returns_abort(self):
        self.assertEqual(resolve_dirty_choice(None), "abort")


class TestResolveUnmergedChoice(unittest.TestCase):
    def test_force_choice_returns_force(self):
        self.assertEqual(resolve_unmerged_choice(UNMERGED_FORCE), "force")

    def test_abort_choice_returns_abort(self):
        self.assertEqual(resolve_unmerged_choice(UNMERGED_ABORT), "abort")

    def test_ctrl_c_none_returns_abort(self):
        self.assertEqual(resolve_unmerged_choice(None), "abort")


class TestPromptDirtyTreeChoice(unittest.TestCase):
    def test_delegates_to_shared_select(self):
        import unittest.mock
        with unittest.mock.patch("devflow_sdk.core.prompts.questionary.checkbox") as mock_checkbox:
            mock_checkbox.return_value.ask.return_value = [DIRTY_DROP]
            result = finish_issue.prompt_dirty_tree_choice("feat/gh65-something")
        self.assertEqual(result, DIRTY_DROP)
        mock_checkbox.assert_called_once()
        message = mock_checkbox.call_args[0][0]
        self.assertIn("feat/gh65-something", message)


class TestPromptUnmergedChoice(unittest.TestCase):
    def test_delegates_to_shared_select(self):
        with unittest.mock.patch("devflow_sdk.core.prompts.questionary.checkbox") as mock_checkbox:
            mock_checkbox.return_value.ask.return_value = [UNMERGED_FORCE]
            result = finish_issue.prompt_unmerged_choice("feat/gh65-something", "main")
        self.assertEqual(result, UNMERGED_FORCE)
        mock_checkbox.assert_called_once()
        message = mock_checkbox.call_args[0][0]
        self.assertIn("feat/gh65-something", message)
        self.assertIn("main", message)


class TestRepositoryScopedRemoval(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (("is_dirty", False), ("_cwd_inside_worktree", False),
                            ("_repo_dir_for", "/repos/main")):
            self.stack.enter_context(unittest.mock.patch.object(finish_issue, name, return_value=value))
        self.context = self.stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
        self.state = self.stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
        self.marker = self.stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell"))
        self.stack.enter_context(unittest.mock.patch.object(finish_issue.os.path, "isdir", return_value=False))
        self.run = self.stack.enter_context(unittest.mock.patch.object(
            finish_issue.subprocess, "run", return_value=unittest.mock.Mock(returncode=0, stderr="")))

    def finish(self, path: str = "/repos/feature") -> bool:
        return finish_issue._finish_one("65", "github", "feat/65", path, "main", False, known_merged=True)

    def test_failure_keeps_context_and_tracking(self) -> None:
        self.run.return_value.returncode = 1
        self.assertFalse(self.finish())
        self.context.assert_not_called()
        self.state.assert_not_called()
        self.marker.assert_not_called()

    def test_missing_wt_keeps_context_and_tracking(self) -> None:
        self.run.side_effect = FileNotFoundError("wt")
        self.assertFalse(self.finish())
        self.context.assert_not_called()
        self.state.assert_not_called()

    def test_unknown_repository_does_not_remove_anything(self) -> None:
        with unittest.mock.patch.object(finish_issue, "_repo_dir_for", return_value=None):
            self.assertFalse(self.finish())
        self.run.assert_not_called()
        self.context.assert_not_called()
        self.state.assert_not_called()

    def test_success_forgets_worktree_only_after_removal(self) -> None:
        def remove(*args: object, **kwargs: object) -> unittest.mock.Mock:
            self.context.assert_not_called()
            self.state.assert_not_called()
            return unittest.mock.Mock(returncode=0, stderr="")

        self.run.side_effect = remove
        self.assertTrue(self.finish())
        self.context.assert_called_once_with("/repos/feature")
        self.state.assert_called_once_with("/repos/feature")
        # Direct batch removal must not leave a switch marker for the shell.
        self.marker.assert_not_called()

    def test_each_removal_uses_its_own_repository(self) -> None:
        with unittest.mock.patch.object(finish_issue, "_repo_dir_for", side_effect=["/repos/one", "/repos/two with spaces"]):
            self.assertTrue(self.finish("/repos/one-feature"))
            self.assertTrue(self.finish("/repos/two-feature"))
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [
            ["wt", "-C", "/repos/one", "remove", "--foreground", "feat/65"],
            ["wt", "-C", "/repos/two with spaces", "remove", "--foreground", "feat/65"],
        ])


class TestMainUnmergedBranchHandling(unittest.TestCase):
    """Exercises the force-delete path when the branch is not yet merged."""

    def _run_main_with(self, unmerged_choice, prepare=False):
        argv = ["finish-issue", "65"] + (["--prepare"] if prepare else [])
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "65", "title": "t"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_repo_dir_for", return_value="/repos/main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "prompt_unmerged_choice",
                return_value=unmerged_choice))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_for_shell", return_value=True))
            mock_force_delete = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_persist_force_delete_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_path_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_clear_force_marker_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            mock_run = stack.enter_context(unittest.mock.patch.object(
                finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_run, mock_force_delete

    def test_abort_choice_exits_1_without_removing(self):
        exit_code, mock_run, mock_force_delete = self._run_main_with(UNMERGED_ABORT)
        self.assertEqual(exit_code, 1)
        mock_run.assert_not_called()
        mock_force_delete.assert_not_called()

    def test_ctrl_c_treated_as_abort(self):
        exit_code, mock_run, mock_force_delete = self._run_main_with(None)
        self.assertEqual(exit_code, 1)
        mock_run.assert_not_called()

    def test_force_choice_calls_wt_remove_with_force_flag(self):
        exit_code, mock_run, mock_force_delete = self._run_main_with(UNMERGED_FORCE)
        self.assertEqual(exit_code, 0)
        mock_run.assert_called_once_with(
            ["wt", "-C", "/repos/main", "remove", "--foreground", "-D", "feat/wt/gh65-something"],
            stdout=None, stderr=unittest.mock.ANY, text=True,
        )

    def test_prepare_mode_force_persists_force_delete_marker(self):
        exit_code, mock_run, mock_force_delete = self._run_main_with(UNMERGED_FORCE, prepare=True)
        self.assertEqual(exit_code, 0)
        mock_force_delete.assert_called_once()
        mock_run.assert_not_called()

    def test_prepare_mode_abort_does_not_persist_force_delete_marker(self):
        exit_code, mock_run, mock_force_delete = self._run_main_with(UNMERGED_ABORT, prepare=True)
        self.assertEqual(exit_code, 1)
        mock_force_delete.assert_not_called()


class TestMainDirtyWorktreeHandling(unittest.TestCase):
    """Exercises the direct (non --prepare) removal path when the worktree
    is dirty. Mocks every external boundary: sys.argv, worktree_finder's
    listing/merge functions, is_dirty, the prompt, and subprocess.run."""

    def _run_main_with(self, is_dirty_return, dirty_choice, prepare=False):
        argv = ["finish-issue", "65"] + (["--prepare"] if prepare else [])
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "65", "title": "t"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_repo_dir_for", return_value="/repos/main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=is_dirty_return))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "prompt_dirty_tree_choice", return_value=dirty_choice))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_for_shell", return_value=True))
            mock_force = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_persist_force_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_path_for_shell", return_value=True))
            mock_clear = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_clear_force_marker_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            mock_run = stack.enter_context(unittest.mock.patch.object(
                finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_run, mock_force, mock_clear

    def test_clean_worktree_calls_wt_remove_without_force(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(is_dirty_return=False, dirty_choice=None)
        mock_run.assert_called_once_with(
            ["wt", "-C", "/repos/main", "remove", "--foreground", "feat/wt/gh65-something"], stdout=None,
            stderr=unittest.mock.ANY, text=True,
        )
        mock_force.assert_not_called()

    def test_dirty_worktree_drop_choice_pre_cleans_then_removes(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=True, dirty_choice=finish_issue.DIRTY_DROP,
        )
        self.assertEqual(mock_run.call_count, 3)
        calls = mock_run.call_args_list
        self.assertEqual(calls[0][0][0], ["git", "-C", "/repos/gh65", "reset", "--hard", "HEAD"])
        self.assertEqual(calls[1][0][0], ["git", "-C", "/repos/gh65", "clean", "-fd"])
        mock_run.assert_called_with(
            ["wt", "-C", "/repos/main", "remove", "--foreground", "feat/wt/gh65-something"], stdout=None,
            stderr=unittest.mock.ANY, text=True,
        )
        mock_force.assert_not_called()  # only used in --prepare mode

    def test_dirty_worktree_abort_choice_exits_1_without_removing(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=True, dirty_choice=finish_issue.DIRTY_ABORT,
        )
        self.assertEqual(exit_code, 1)
        mock_run.assert_not_called()

    def test_dirty_worktree_ctrl_c_treated_as_abort(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=True, dirty_choice=None,
        )
        self.assertEqual(exit_code, 1)
        mock_run.assert_not_called()

    def test_prepare_mode_dirty_drop_persists_force_marker(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=True, dirty_choice=finish_issue.DIRTY_DROP, prepare=True,
        )
        self.assertEqual(exit_code, 0)
        mock_force.assert_called_once()
        mock_run.assert_not_called()  # --prepare never calls wt remove itself

    def test_prepare_mode_clean_worktree_does_not_persist_force_marker(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=False, dirty_choice=None, prepare=True,
        )
        self.assertEqual(exit_code, 0)
        mock_force.assert_not_called()

    def test_prepare_mode_always_clears_stale_force_marker(self):
        exit_code, mock_run, mock_force, mock_clear = self._run_main_with(
            is_dirty_return=False, dirty_choice=None, prepare=True,
        )
        self.assertEqual(exit_code, 0)
        mock_clear.assert_called_once()


class TestMainIssueContextCleanup(unittest.TestCase):
    """Verify remove_issue_context is called before the dirty check."""

    def _run_main(self, is_dirty_return=False):
        argv = ["finish-issue", "65"]
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)
        call_order = []

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "65", "title": "t"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty",
                side_effect=lambda p: call_order.append("is_dirty") or is_dirty_return))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "prompt_dirty_tree_choice",
                return_value=finish_issue.DIRTY_ABORT))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            _patch_close_intellij(stack)
            mock_remove = stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context",
                side_effect=lambda p: call_order.append("remove_issue_context")))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
            except SystemExit:
                pass
        return mock_remove, call_order

    def test_remove_issue_context_called_with_worktree_path(self):
        mock_remove, _ = self._run_main()
        mock_remove.assert_called_once_with("/repos/gh65")

    def test_dirty_check_called_before_remove_issue_context(self):
        _, call_order = self._run_main()
        self.assertIn("remove_issue_context", call_order)
        self.assertIn("is_dirty", call_order)
        self.assertLess(
            call_order.index("is_dirty"),
            call_order.index("remove_issue_context"),
        )


class TestMainIssueAutoDetection(unittest.TestCase):
    """Exercises issue resolution: CLI arg (fetch) vs no-arg (CWD detection or picker)."""

    def _base_patches(self, argv, tracked_worktrees=None, find_return=None, cwd_inside=False):
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)
        fetched_issue = {"source": "github", "id": "65", "title": "t"}
        if tracked_worktrees is None:
            tracked_worktrees = []
        if find_return is None:
            find_return = [match]
        return dict(
            argv=argv,
            worktrees=worktrees,
            fetched_issue=fetched_issue,
            tracked_worktrees=tracked_worktrees,
            find_return=find_return,
            cwd_inside=cwd_inside,
        )

    def _run(self, argv, tracked_worktrees=None, find_return=None, checkbox_return=None):
        cfg = self._base_patches(argv, tracked_worktrees=tracked_worktrees, find_return=find_return)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            mock_fetch = stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value=cfg["fetched_issue"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "list_tracked_worktrees",
                return_value=cfg["tracked_worktrees"]))
            mock_checkbox = stack.enter_context(unittest.mock.patch.object(finish_issue, "checkbox",
                return_value=checkbox_return))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees",
                return_value=cfg["worktrees"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue",
                return_value=cfg["find_return"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_fetch, mock_checkbox

    def test_cli_arg_calls_fetch_skips_tracking_check(self):
        exit_code, mock_fetch, mock_checkbox = self._run(["finish-issue", "65"])
        self.assertEqual(exit_code, 0)
        mock_fetch.assert_called_once_with("65")
        mock_checkbox.assert_not_called()

    def test_no_arg_cwd_is_tracked_worktree_skips_fetch(self):
        from devflow_sdk.worktree_state import WorktreeEntry
        entry = WorktreeEntry(path="/repos/gh65", ticket_id="65", source="github")
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", ["finish-issue"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            mock_fetch = stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "list_tracked_worktrees",
                return_value=[entry]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree",
                side_effect=[True, False]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees",
                return_value=[{"branch": "main", "path": "/repos/main", "is_main": True}]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        self.assertEqual(exit_code, 0)
        mock_fetch.assert_not_called()

    def test_no_arg_empty_tracked_list_exits_0(self):
        exit_code, mock_fetch, mock_checkbox = self._run(["finish-issue"], tracked_worktrees=[])
        self.assertEqual(exit_code, 0)
        mock_fetch.assert_not_called()
        mock_checkbox.assert_not_called()

    def test_no_arg_picker_selection_skips_fetch(self):
        from devflow_sdk.worktree_state import WorktreeEntry
        entry = WorktreeEntry(path="/repos/gh65", ticket_id="65", source="github")
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)
        exit_code, mock_fetch, mock_checkbox = self._run(
            ["finish-issue"],
            tracked_worktrees=[entry],
            find_return=[match],
            checkbox_return=["/repos/gh65"],
        )
        self.assertEqual(exit_code, 0)
        mock_fetch.assert_not_called()
        mock_checkbox.assert_called_once()
        choices = mock_checkbox.call_args[0][1]
        self.assertEqual([c.value for c in choices], ["/repos/gh65"])
        self.assertIn("65 (github) → /repos/gh65", choices[0].title)

    def test_no_arg_picker_cancel_exits_1(self):
        from devflow_sdk.worktree_state import WorktreeEntry
        entry = WorktreeEntry(path="/repos/gh65", ticket_id="65", source="github")
        exit_code, mock_fetch, mock_checkbox = self._run(
            ["finish-issue"],
            tracked_worktrees=[entry],
            checkbox_return=None,
        )
        self.assertEqual(exit_code, 1)
        mock_fetch.assert_not_called()


class TestCheckShellFunctionCalledInFinishIssue(unittest.TestCase):
    def _make_worktree(self):
         return Workspace(branch="feat/gh-42", path="/repos/feat-gh-42", is_main=False)

    def test_check_shell_function_called_with_finish_issue_sentinel_and_prepare(self):
        wt = self._make_worktree()

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", ["finish-issue", "42"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            mock_csf = stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "42", "title": "t",
                              "body": "", "comments": [], "issuetype": "", "labels": []}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=[wt]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[wt]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_for_shell"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
            except SystemExit:
                pass

        mock_csf.assert_called_once()
        sentinel_arg = mock_csf.call_args[0][0]
        required_content_kwarg = mock_csf.call_args[1].get("required_content")
        self.assertIn("finish-issue shell integration", sentinel_arg)
        self.assertIsNotNone(required_content_kwarg)
        fragments = [required_content_kwarg] if isinstance(required_content_kwarg, str) else required_content_kwarg
        self.assertTrue(any("--prepare" in f for f in fragments))
        self.assertTrue(any(".finish-issue-force" in f for f in fragments))
        self.assertTrue(any("finish-issue-worktree-path" in f for f in fragments))


class TestMainWorktreeStateIntegration(unittest.TestCase):
    def _run_main(self, prepare=False):
        argv = ["finish-issue", "65"] + (["--prepare"] if prepare else [])
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "65", "title": "t"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_worktree_path_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_clear_force_marker_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            _patch_close_intellij(stack)
            mock_remove = stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
            except SystemExit:
                pass
        return mock_remove

    def test_remove_worktree_called_in_direct_path(self):
        mock_remove = self._run_main(prepare=False)
        mock_remove.assert_called_once_with("/repos/gh65")

    def test_prepare_keeps_tracking_until_shell_removal_succeeds(self):
        mock_remove = self._run_main(prepare=True)
        mock_remove.assert_not_called()

    def test_finalize_removal_updates_tracking_without_running_git(self) -> None:
        with (unittest.mock.patch("sys.argv", ["finish-issue", "--finalize-removal", "/repos/removed"]),
              unittest.mock.patch.object(finish_issue.os.path, "lexists", return_value=False),
              unittest.mock.patch.object(finish_issue, "remove_issue_context") as context,
              unittest.mock.patch.object(finish_issue, "remove_worktree") as state,
              unittest.mock.patch.object(finish_issue, "check_manager") as manager):
            finish_issue.main()
        context.assert_called_once_with("/repos/removed")
        state.assert_called_once_with("/repos/removed")
        manager.assert_not_called()

    def test_finalize_refuses_a_worktree_that_still_has_git_metadata(self) -> None:
        with (unittest.mock.patch("sys.argv", ["finish-issue", "--finalize-removal", "/repos/live"]),
              unittest.mock.patch.object(finish_issue.os.path, "lexists", return_value=True),
              unittest.mock.patch.object(finish_issue, "remove_worktree") as state):
            with self.assertRaises(SystemExit) as raised:
                finish_issue.main()
        self.assertEqual(raised.exception.code, 1)
        state.assert_not_called()


class TestMultiIssueSelection(unittest.TestCase):
    """Exercises multi-issue batch finishing via positional args."""

    def _run_multi(self, issue_keys, merged=True, dirty=False):
        argv = ["finish-issue"] + issue_keys
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]

        def make_match(key):
            return Workspace(branch=f"feat/wt/gh{key}", path=f"/repos/gh{key}", is_main=False)

        fetched = {k: {"source": "github", "id": k, "title": f"Issue {k}"} for k in issue_keys}
        matches = {k: [make_match(k)] for k in issue_keys}

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                side_effect=lambda k: fetched[k]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees",
                return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue",
                side_effect=lambda issue_id, source: matches[issue_id]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=merged))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=dirty))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            mock_remove_wt = stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            mock_run = stack.enter_context(unittest.mock.patch.object(
                finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_run, mock_remove_wt

    def test_multi_arg_removes_all_worktrees(self):
        exit_code, mock_run, mock_remove_wt = self._run_multi(["65", "66"])
        self.assertEqual(exit_code, 0)
        self.assertEqual(mock_remove_wt.call_count, 2)
        paths = {call[0][0] for call in mock_remove_wt.call_args_list}
        self.assertEqual(paths, {"/repos/gh65", "/repos/gh66"})

    def test_multi_arg_never_uses_prepare_mode(self):
        """In multi-issue mode, dotfile persistence functions must not be called."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", ["finish-issue", "65", "66"]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                side_effect=lambda k: {"source": "github", "id": k, "title": f"Issue {k}"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees",
                return_value=[{"branch": "main", "path": "/repos/main", "is_main": True}]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue",
                side_effect=lambda issue_id, source: [
                    Workspace(branch=f"feat/wt/gh{issue_id}", path=f"/repos/gh{issue_id}", is_main=False)
                ]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            mock_persist = stack.enter_context(unittest.mock.patch.object(
                finish_issue, "_persist_worktree_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            _patch_close_intellij(stack)
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
            except SystemExit:
                pass
        mock_persist.assert_not_called()


class TestIntelliJClose(unittest.TestCase):
    """Exercises the IntelliJ close step in _close_intellij_for_issue."""

    def _run_with_intellij_result(self, intellij_result, user_choice=None):
        argv = ["finish-issue", "65"]
        worktrees = [{"branch": "main", "path": "/repos/main", "is_main": True}]
        match = Workspace(branch="feat/wt/gh65-something", path="/repos/gh65", is_main=False)

        with contextlib.ExitStack() as stack:
            stack.enter_context(unittest.mock.patch("sys.argv", argv))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_manager"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "check_shell_function"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "fetch",
                return_value={"source": "github", "id": "65", "title": "t"}))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "query_worktrees", return_value=worktrees))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "find_for_issue", return_value=[match]))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "get_main_branch", return_value="main"))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_merged", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "is_dirty", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_persist_branch_for_shell", return_value=True))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "_cwd_inside_worktree", return_value=False))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_issue_context"))
            mock_remove_wt = stack.enter_context(unittest.mock.patch.object(finish_issue, "remove_worktree"))
            stack.enter_context(unittest.mock.patch.object(
                finish_issue, "close_intellij_project", return_value=intellij_result))
            stack.enter_context(unittest.mock.patch.object(finish_issue, "select", return_value=user_choice))
            stack.enter_context(unittest.mock.patch.object(finish_issue.subprocess, "run",
                return_value=unittest.mock.MagicMock(returncode=0, stderr="")))
            try:
                finish_issue.main()
                exit_code = 0
            except SystemExit as e:
                exit_code = e.code
        return exit_code, mock_remove_wt

    def test_not_running_continues_normally(self):
        exit_code, mock_remove_wt = self._run_with_intellij_result("not_running")
        self.assertEqual(exit_code, 0)
        mock_remove_wt.assert_called_once()

    def test_closed_continues_normally(self):
        exit_code, mock_remove_wt = self._run_with_intellij_result("closed")
        self.assertEqual(exit_code, 0)
        mock_remove_wt.assert_called_once()

    def test_failed_continue_choice_proceeds(self):
        exit_code, mock_remove_wt = self._run_with_intellij_result(
            "failed", user_choice=finish_issue.INTELLIJ_CONTINUE
        )
        self.assertEqual(exit_code, 0)
        mock_remove_wt.assert_called_once()

    def test_failed_skip_choice_aborts_issue(self):
        exit_code, mock_remove_wt = self._run_with_intellij_result(
            "failed", user_choice=finish_issue.INTELLIJ_SKIP
        )
        self.assertEqual(exit_code, 1)
        mock_remove_wt.assert_not_called()

    def test_failed_ctrl_c_aborts_issue(self):
        exit_code, mock_remove_wt = self._run_with_intellij_result(
            "failed", user_choice=None
        )
        self.assertEqual(exit_code, 1)
        mock_remove_wt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
