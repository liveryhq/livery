"""Git access for the livery ecosystem, every call a function of the repository's root.

Reach for the named reader or mover first: [livery.git.position][]
for where a checkout stands, [livery.git.fetch][] and
[livery.git.push_force][] for the network, [livery.git.commit_all][]
for a commit. [livery.git.run][] and [livery.git.call][] are the door
for a subcommand no function names yet: `run` raises
[livery.git.GitError][] on a non-zero exit, `call` returns the result
whatever the code.

Nothing is held between calls, so a function may be called from any
process at any time and answers what git holds at that moment.

The package is also a footman plugin, `plugin("livery.git")`: its hook
gives every task's git the ssh command that shares one connection per
host ([livery.git.ssh_environment][]), the tools' identity when the
person has none ([livery.git.tool_identity][]), an editor that never
opens, and what a task marks for itself with [livery.git.identity][]
and [livery.git.unsigned][].

The state store, JSON rows on git refs, is here too: a
[livery.git.StateStore][] built with a caller's policy, the
[livery.git.Series][] and [livery.git.Keyed][] declarations that read
and write through it, and the snapshots that make a run's reads one
listing and one fetch.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# one private module (such as `_pytest_isolation`) never loads the rest.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.git import testing as testing
    from livery.git._environment import config_environment as config_environment
    from livery.git._environment import identity_environment as identity_environment
    from livery.git._environment import tool_identity as tool_identity
    from livery.git._marks import identity as identity
    from livery.git._marks import unsigned as unsigned
    from livery.git._ops import GitDirs as GitDirs
    from livery.git._ops import GitError as GitError
    from livery.git._ops import acquire_active_lease as acquire_active_lease
    from livery.git._ops import add as add
    from livery.git._ops import add_remote as add_remote
    from livery.git._ops import amend_all as amend_all
    from livery.git._ops import any_head as any_head
    from livery.git._ops import auth_env as auth_env
    from livery.git._ops import author_email as author_email
    from livery.git._ops import behind_base as behind_base
    from livery.git._ops import blob_at as blob_at
    from livery.git._ops import blobs_at as blobs_at
    from livery.git._ops import call as call
    from livery.git._ops import changed_between as changed_between
    from livery.git._ops import changed_paths as changed_paths
    from livery.git._ops import clean as clean
    from livery.git._ops import commit_all as commit_all
    from livery.git._ops import commit_message as commit_message
    from livery.git._ops import commit_time as commit_time
    from livery.git._ops import commit_tree as commit_tree
    from livery.git._ops import commits_since as commits_since
    from livery.git._ops import config_get as config_get
    from livery.git._ops import config_regexp as config_regexp
    from livery.git._ops import config_set as config_set
    from livery.git._ops import config_unset as config_unset
    from livery.git._ops import conflicts_with_base as conflicts_with_base
    from livery.git._ops import create_branch as create_branch
    from livery.git._ops import current_branch as current_branch
    from livery.git._ops import delete_branch as delete_branch
    from livery.git._ops import detach as detach
    from livery.git._ops import dirty_paths as dirty_paths
    from livery.git._ops import dry_run_guard as dry_run_guard
    from livery.git._ops import fetch as fetch
    from livery.git._ops import fetch_tag as fetch_tag
    from livery.git._ops import fetch_tags as fetch_tags
    from livery.git._ops import file_at as file_at
    from livery.git._ops import files_in_commit as files_in_commit
    from livery.git._ops import first_parent_trees as first_parent_trees
    from livery.git._ops import git_dirs as git_dirs
    from livery.git._ops import has_commits as has_commits
    from livery.git._ops import has_remote as has_remote
    from livery.git._ops import head_body as head_body
    from livery.git._ops import head_message as head_message
    from livery.git._ops import head_sha as head_sha
    from livery.git._ops import head_subject as head_subject
    from livery.git._ops import holds_commit as holds_commit
    from livery.git._ops import index_paths as index_paths
    from livery.git._ops import integrate as integrate
    from livery.git._ops import is_ancestor as is_ancestor
    from livery.git._ops import is_clean as is_clean
    from livery.git._ops import is_dry_run as is_dry_run
    from livery.git._ops import is_sparse_checkout as is_sparse_checkout
    from livery.git._ops import last_commit_touching as last_commit_touching
    from livery.git._ops import local_branch_exists as local_branch_exists
    from livery.git._ops import local_branches as local_branches
    from livery.git._ops import log_paths as log_paths
    from livery.git._ops import ls_files as ls_files
    from livery.git._ops import ls_remote as ls_remote
    from livery.git._ops import main_checkout as main_checkout
    from livery.git._ops import merge_base as merge_base
    from livery.git._ops import merge_parents as merge_parents
    from livery.git._ops import merge_tree as merge_tree
    from livery.git._ops import object_id as object_id
    from livery.git._ops import object_ids as object_ids
    from livery.git._ops import object_texts as object_texts
    from livery.git._ops import oneline as oneline
    from livery.git._ops import other_active_leases as other_active_leases
    from livery.git._ops import paths_between as paths_between
    from livery.git._ops import position as position
    from livery.git._ops import push as push
    from livery.git._ops import push_force as push_force
    from livery.git._ops import push_refspec as push_refspec
    from livery.git._ops import recent_commits as recent_commits
    from livery.git._ops import remote_branches as remote_branches
    from livery.git._ops import remote_head as remote_head
    from livery.git._ops import remote_tags as remote_tags
    from livery.git._ops import remote_url as remote_url
    from livery.git._ops import remotes as remotes
    from livery.git._ops import reset_hard as reset_hard
    from livery.git._ops import restore as restore
    from livery.git._ops import run as run
    from livery.git._ops import set_remote_url as set_remote_url
    from livery.git._ops import sha_of as sha_of
    from livery.git._ops import staged_text as staged_text
    from livery.git._ops import staged_texts as staged_texts
    from livery.git._ops import subjects_ahead as subjects_ahead
    from livery.git._ops import switch as switch
    from livery.git._ops import switch_new as switch_new
    from livery.git._ops import tag_dates as tag_dates
    from livery.git._ops import tags as tags
    from livery.git._ops import tracking_branches as tracking_branches
    from livery.git._ops import tracks as tracks
    from livery.git._ops import tree_diff as tree_diff
    from livery.git._ops import tree_entries as tree_entries
    from livery.git._ops import tree_glob_blobs as tree_glob_blobs
    from livery.git._ops import unmerged_paths as unmerged_paths
    from livery.git._ops import unpushed as unpushed
    from livery.git._ops import unstage as unstage
    from livery.git._ops import working_tree_id as working_tree_id
    from livery.git._ops import worktree_add as worktree_add
    from livery.git._ops import worktree_remove as worktree_remove
    from livery.git._ssh import master_up as master_up
    from livery.git._ssh import record_unsupported as record_unsupported
    from livery.git._ssh import remote_host as remote_host
    from livery.git._ssh import ssh_command as ssh_command
    from livery.git._ssh import ssh_environment as ssh_environment
    from livery.git._ssh import ssh_sockets as ssh_sockets
    from livery.git._store import FETCHED as FETCHED
    from livery.git._store import FETCHED_NAMESPACE as FETCHED_NAMESPACE
    from livery.git._store import LOCAL_NAMESPACE as LOCAL_NAMESPACE
    from livery.git._store import NAMESPACE as NAMESPACE
    from livery.git._store import RUN_PREFIX as RUN_PREFIX
    from livery.git._store import TRACE_NAMESPACE as TRACE_NAMESPACE
    from livery.git._store import WHOLE as WHOLE
    from livery.git._store import Fetched as Fetched
    from livery.git._store import Keyed as Keyed
    from livery.git._store import Read as Read
    from livery.git._store import ReadBytes as ReadBytes
    from livery.git._store import RefMerge as RefMerge
    from livery.git._store import RefPut as RefPut
    from livery.git._store import Row as Row
    from livery.git._store import Rows as Rows
    from livery.git._store import Series as Series
    from livery.git._store import Skipped as Skipped
    from livery.git._store import StateStore as StateStore
    from livery.git._store import drop as drop
    from livery.git._store import drop_many as drop_many
    from livery.git._store import fetch_store as fetch_store
    from livery.git._store import fetched_snapshot as fetched_snapshot
    from livery.git._store import list_refs as list_refs
    from livery.git._store import merge_refs as merge_refs
    from livery.git._store import put as put
    from livery.git._store import put_many as put_many
    from livery.git._store import read as read
    from livery.git._store import read_bytes as read_bytes
    from livery.git._store import remote_snapshot as remote_snapshot
    from livery.git._store import slug as slug
    from livery.git._store import sweep as sweep

__version__: str = _distribution_version("livery-git")

__all__ = [
    "FETCHED",
    "FETCHED_NAMESPACE",
    "LOCAL_NAMESPACE",
    "NAMESPACE",
    "RUN_PREFIX",
    "TRACE_NAMESPACE",
    "WHOLE",
    "Fetched",
    "GitDirs",
    "GitError",
    "Keyed",
    "Read",
    "ReadBytes",
    "RefMerge",
    "RefPut",
    "Row",
    "Rows",
    "Series",
    "Skipped",
    "StateStore",
    "__version__",
    "acquire_active_lease",
    "add",
    "add_remote",
    "amend_all",
    "any_head",
    "auth_env",
    "author_email",
    "behind_base",
    "blob_at",
    "blobs_at",
    "call",
    "changed_between",
    "changed_paths",
    "clean",
    "commit_all",
    "commit_message",
    "commit_time",
    "commit_tree",
    "commits_since",
    "config_environment",
    "config_get",
    "config_regexp",
    "config_set",
    "config_unset",
    "conflicts_with_base",
    "create_branch",
    "current_branch",
    "delete_branch",
    "detach",
    "dirty_paths",
    "drop",
    "drop_many",
    "dry_run_guard",
    "fetch",
    "fetch_store",
    "fetch_tag",
    "fetch_tags",
    "fetched_snapshot",
    "file_at",
    "files_in_commit",
    "first_parent_trees",
    "git_dirs",
    "has_commits",
    "has_remote",
    "head_body",
    "head_message",
    "head_sha",
    "head_subject",
    "holds_commit",
    "identity",
    "identity_environment",
    "index_paths",
    "integrate",
    "is_ancestor",
    "is_clean",
    "is_dry_run",
    "is_sparse_checkout",
    "last_commit_touching",
    "list_refs",
    "local_branch_exists",
    "local_branches",
    "log_paths",
    "ls_files",
    "ls_remote",
    "main_checkout",
    "master_up",
    "merge_base",
    "merge_parents",
    "merge_refs",
    "merge_tree",
    "object_id",
    "object_ids",
    "object_texts",
    "oneline",
    "other_active_leases",
    "paths_between",
    "position",
    "push",
    "push_force",
    "push_refspec",
    "put",
    "put_many",
    "read",
    "read_bytes",
    "recent_commits",
    "record_unsupported",
    "remote_branches",
    "remote_head",
    "remote_host",
    "remote_snapshot",
    "remote_tags",
    "remote_url",
    "remotes",
    "reset_hard",
    "restore",
    "run",
    "set_remote_url",
    "sha_of",
    "slug",
    "ssh_command",
    "ssh_environment",
    "ssh_sockets",
    "staged_text",
    "staged_texts",
    "subjects_ahead",
    "sweep",
    "switch",
    "switch_new",
    "tag_dates",
    "tags",
    "testing",
    "tool_identity",
    "tracking_branches",
    "tracks",
    "tree_diff",
    "tree_entries",
    "tree_glob_blobs",
    "unmerged_paths",
    "unpushed",
    "unsigned",
    "unstage",
    "working_tree_id",
    "worktree_add",
    "worktree_remove",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "FETCHED": "livery.git._store",
    "FETCHED_NAMESPACE": "livery.git._store",
    "LOCAL_NAMESPACE": "livery.git._store",
    "NAMESPACE": "livery.git._store",
    "RUN_PREFIX": "livery.git._store",
    "TRACE_NAMESPACE": "livery.git._store",
    "WHOLE": "livery.git._store",
    "Fetched": "livery.git._store",
    "GitDirs": "livery.git._ops",
    "GitError": "livery.git._ops",
    "Keyed": "livery.git._store",
    "Read": "livery.git._store",
    "ReadBytes": "livery.git._store",
    "RefMerge": "livery.git._store",
    "RefPut": "livery.git._store",
    "Row": "livery.git._store",
    "Rows": "livery.git._store",
    "Series": "livery.git._store",
    "Skipped": "livery.git._store",
    "StateStore": "livery.git._store",
    "acquire_active_lease": "livery.git._ops",
    "add": "livery.git._ops",
    "add_remote": "livery.git._ops",
    "amend_all": "livery.git._ops",
    "any_head": "livery.git._ops",
    "auth_env": "livery.git._ops",
    "author_email": "livery.git._ops",
    "behind_base": "livery.git._ops",
    "blob_at": "livery.git._ops",
    "blobs_at": "livery.git._ops",
    "call": "livery.git._ops",
    "changed_between": "livery.git._ops",
    "changed_paths": "livery.git._ops",
    "clean": "livery.git._ops",
    "commit_all": "livery.git._ops",
    "commit_message": "livery.git._ops",
    "commit_time": "livery.git._ops",
    "commit_tree": "livery.git._ops",
    "commits_since": "livery.git._ops",
    "config_environment": "livery.git._environment",
    "config_get": "livery.git._ops",
    "config_regexp": "livery.git._ops",
    "config_set": "livery.git._ops",
    "config_unset": "livery.git._ops",
    "conflicts_with_base": "livery.git._ops",
    "create_branch": "livery.git._ops",
    "current_branch": "livery.git._ops",
    "delete_branch": "livery.git._ops",
    "detach": "livery.git._ops",
    "dirty_paths": "livery.git._ops",
    "drop": "livery.git._store",
    "drop_many": "livery.git._store",
    "dry_run_guard": "livery.git._ops",
    "fetch": "livery.git._ops",
    "fetch_store": "livery.git._store",
    "fetch_tag": "livery.git._ops",
    "fetch_tags": "livery.git._ops",
    "fetched_snapshot": "livery.git._store",
    "file_at": "livery.git._ops",
    "files_in_commit": "livery.git._ops",
    "first_parent_trees": "livery.git._ops",
    "git_dirs": "livery.git._ops",
    "has_commits": "livery.git._ops",
    "has_remote": "livery.git._ops",
    "head_body": "livery.git._ops",
    "head_message": "livery.git._ops",
    "head_sha": "livery.git._ops",
    "holds_commit": "livery.git._ops",
    "head_subject": "livery.git._ops",
    "identity": "livery.git._marks",
    "identity_environment": "livery.git._environment",
    "index_paths": "livery.git._ops",
    "integrate": "livery.git._ops",
    "is_ancestor": "livery.git._ops",
    "is_clean": "livery.git._ops",
    "is_dry_run": "livery.git._ops",
    "is_sparse_checkout": "livery.git._ops",
    "last_commit_touching": "livery.git._ops",
    "list_refs": "livery.git._store",
    "local_branch_exists": "livery.git._ops",
    "local_branches": "livery.git._ops",
    "log_paths": "livery.git._ops",
    "ls_files": "livery.git._ops",
    "ls_remote": "livery.git._ops",
    "main_checkout": "livery.git._ops",
    "master_up": "livery.git._ssh",
    "merge_base": "livery.git._ops",
    "merge_parents": "livery.git._ops",
    "merge_refs": "livery.git._store",
    "merge_tree": "livery.git._ops",
    "object_id": "livery.git._ops",
    "object_ids": "livery.git._ops",
    "object_texts": "livery.git._ops",
    "oneline": "livery.git._ops",
    "other_active_leases": "livery.git._ops",
    "paths_between": "livery.git._ops",
    "position": "livery.git._ops",
    "push": "livery.git._ops",
    "push_force": "livery.git._ops",
    "push_refspec": "livery.git._ops",
    "put": "livery.git._store",
    "put_many": "livery.git._store",
    "read": "livery.git._store",
    "read_bytes": "livery.git._store",
    "recent_commits": "livery.git._ops",
    "record_unsupported": "livery.git._ssh",
    "remote_branches": "livery.git._ops",
    "remote_head": "livery.git._ops",
    "remote_host": "livery.git._ssh",
    "remote_snapshot": "livery.git._store",
    "remote_tags": "livery.git._ops",
    "remote_url": "livery.git._ops",
    "remotes": "livery.git._ops",
    "reset_hard": "livery.git._ops",
    "restore": "livery.git._ops",
    "run": "livery.git._ops",
    "set_remote_url": "livery.git._ops",
    "sha_of": "livery.git._ops",
    "slug": "livery.git._store",
    "ssh_command": "livery.git._ssh",
    "ssh_environment": "livery.git._ssh",
    "ssh_sockets": "livery.git._ssh",
    "staged_text": "livery.git._ops",
    "staged_texts": "livery.git._ops",
    "subjects_ahead": "livery.git._ops",
    "sweep": "livery.git._store",
    "switch": "livery.git._ops",
    "switch_new": "livery.git._ops",
    "tag_dates": "livery.git._ops",
    "tags": "livery.git._ops",
    "tool_identity": "livery.git._environment",
    "tracking_branches": "livery.git._ops",
    "tracks": "livery.git._ops",
    "tree_diff": "livery.git._ops",
    "tree_entries": "livery.git._ops",
    "tree_glob_blobs": "livery.git._ops",
    "unmerged_paths": "livery.git._ops",
    "unpushed": "livery.git._ops",
    "unsigned": "livery.git._marks",
    "unstage": "livery.git._ops",
    "working_tree_id": "livery.git._ops",
    "worktree_add": "livery.git._ops",
    "worktree_remove": "livery.git._ops",
}


#: The public package under the root, imported when its name is first read.
_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read.

    The value is never kept here, so a test that patches the name in
    its module is read through.
    """
    import importlib

    if name in _PACKAGES:
        return importlib.import_module(f"livery.git.{name}")
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module 'livery.git' has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)
