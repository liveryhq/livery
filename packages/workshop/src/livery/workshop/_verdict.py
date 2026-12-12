"""Forge/CI run watching, rate-limit pacing, and verdict result types.

Holds the neutral run-watcher machinery (`follow`, `Pending`, `Pace`,
`Transient`, `JobWatch`, `FollowTimedOut`, `ForgeUnreachable`) and the
shared `Verdict` dataclass plus stable exit codes that workflow and
queue extensions return. Pull request classification (`classify`,
`follow_pull_request`) lives in the ``workflow`` extension.

Exit codes:
    10: the merge would conflict; bring the base in (`fm rebase --merge`) and re-submit.
    11: nothing will merge it; the pull request is not armed.
    12: the pull request is closed unmerged.
    13: CI is red; the message names the failing job.
    14: still in flight when the watch deadline passed.
    15: the forge was unreachable past the transient budget.
    16: green and armed with no merge; the server lost the evaluation.
    17: the head is behind the base; run `fm rebase --merge` and re-submit.
    18: runs are still moving or none has started (`ci.status`).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from livery.forge import (
    ForgeError,
    Job,
    RateBudget,
    RateLimited,
    Repository,
)

EXIT_CONFLICTS = 10
EXIT_DISARMED = 11
EXIT_CLOSED = 12
EXIT_CI_FAILED = 13
EXIT_TIMEOUT = 14
EXIT_UNREACHABLE = 15
EXIT_STALLED = 16
EXIT_BEHIND = 17
#: ``ci.status``'s exit while the head's runs are still moving, or
#: none has started: the state a script waits on.
EXIT_PENDING = 18

#: Consecutive unreadable polls before a watch gives up with 15.
_UNREACHABLE_BUDGET = 5


#: The share of the forge's API budget below which a watch slows its
#: polling, so one long watch never spends what every other caller needs.
LOW_BUDGET = 0.2

#: About how many requests one poll of a watch makes: the pull request,
#: its checks and their jobs.
REQUESTS_PER_POLL = 10

#: How long a watch waits when the forge refuses with no reset time.
UNSAID_RESET = 60.0


def paced(interval: float, budget: RateBudget | None, *, now: float) -> float:
    """The seconds to wait before the next poll, given what is left of the budget.

    *interval* while the budget is ample or unknown. Below
    [livery.workshop._verdict.LOW_BUDGET] of it, the polls left are
    spread over the time until it renews, so the watch never spends it.
    """
    if budget is None or budget.limit <= 0 or budget.reset_at is None:
        return interval
    if budget.remaining >= budget.limit * LOW_BUDGET:
        return interval
    polls = max(budget.remaining // REQUESTS_PER_POLL, 1)
    return max(interval, (budget.reset_at - now) / polls)


def _duration(seconds: float) -> str:
    """*seconds* as a person reads a wait: seconds under two minutes, minutes above."""
    if seconds < 120:
        return f"{seconds:.0f}s"
    return f"{seconds / 60:.0f} min"


def wait_for_reset(error: RateLimited, *, now: float) -> float:
    """The seconds a watch waits for a spent budget: until it returns, and a margin."""
    if error.reset_at is None:
        return UNSAID_RESET
    return max(error.reset_at - now, 0.0) + 5.0


class Pace:
    """A watch's waits between polls of the forge.

    The interval while the API budget is ample; slower while it is low
    ([livery.workshop._verdict.paced][]), said once; and a spent budget
    waited out until it returns, said with the forge's own refusal.
    """

    def __init__(
        self, interval: float, *, sleep: Callable[[float], None] | None = None
    ) -> None:
        """Pace polls *interval* seconds apart while the budget allows.

        Args:
            interval: Seconds between polls while the budget is ample.
            sleep: What waits; `time.sleep` when None, looked up at
                each wait.
        """
        self.interval = interval
        self._sleep = sleep
        self._slowed = False

    def _wait(self, seconds: float) -> None:
        """Wait *seconds* with the sleep this pace was given."""
        (time.sleep if self._sleep is None else self._sleep)(seconds)

    def rest(self, repo: Repository) -> None:
        """Sleep until the next poll, slowed while *repo*'s forge budget is low."""
        wait = paced(self.interval, repo.rate_budget(), now=time.time())
        slowed = wait > self.interval
        if slowed and not self._slowed:
            print(
                f"  the forge's API budget is low; polling every {wait:.0f}s"
                " until it renews"
            )
        self._slowed = slowed
        self._wait(wait)

    def wait_out(self, error: RateLimited) -> float:
        """Sleep until a spent budget returns; the seconds waited.

        A caller with a deadline moves it by the wait: the forge's
        budget, not the work being watched, took the time.
        """
        wait = wait_for_reset(error, now=time.time())
        print(f"  {error}; waiting {_duration(wait)}, then watching again")
        self._wait(wait)
        return wait


class Transient:
    """A bounded run of unreadable polls: each printed once, the budget ends it.

    A transport error during a poll is a retry, not a verdict: the
    server dropped a connection, answered 5xx, or timed out, and the
    next poll may answer. `note` prints the error with its place in
    the run and returns True when the run has reached the budget;
    `reset` is the answered poll that ends the run. `giving_up` is
    the last line a watcher prints before exiting 15.

    Attributes:
        budget: The consecutive failures the watcher tolerates.
        interval: The seconds between polls, for the line that says
            how long the forge was unreachable.
        count: The failures in the current run.
        last: The last error's words.
    """

    def __init__(self, *, budget: int = _UNREACHABLE_BUDGET, interval: float = 15):
        self.budget: int = budget
        self.interval: float = interval
        self.count: int = 0
        self.last: str = ""

    def note(self, error: Exception) -> bool:
        """Print *error* as one failure of the run; True when the run is spent."""
        self.count += 1
        self.last = str(error)
        print(f"  forge unreachable ({self.count}/{self.budget}): {error}")
        return self.count >= self.budget

    def reset(self) -> None:
        """An answered poll ends the run."""
        self.count = 0

    def giving_up(self, subject: str) -> str:
        """The line for a spent budget: how long, the last error, and *subject*."""
        seconds = self.budget * self.interval
        return (
            f"  giving up: the forge was unreachable for {self.budget} consecutive"
            f" polls ({seconds:.0f}s at {self.interval:.0f}s); last error:"
            f" {self.last}; {subject}"
        )


@dataclass(frozen=True)
class Pending:
    """What one poll answers while the thing followed is not there yet.

    Attributes:
        line: The line the follow prints when the state changes, and
            again at its quiet cadence while the state holds; empty
            prints nothing.
        key: What tells one pending state from another; the line
            when empty.
    """

    line: str = ""
    key: str = ""

    @property
    def state(self) -> str:
        """The key, or the line when no key was given."""
        return self.key or self.line


class FollowTimedOut(Exception):
    """A follow reached its deadline with the thing followed still pending.

    Attributes:
        subject: What was followed, in the caller's words.
        timeout: The seconds the follow waited.
        last: The last pending answer, for the caller's own line.
    """

    def __init__(self, subject: str, timeout: float, last: Pending) -> None:
        super().__init__(f"{subject}: still pending after {timeout:.0f}s")
        self.subject = subject
        self.timeout = timeout
        self.last = last


class ForgeUnreachable(Exception):
    """A follow spent its transient budget on unreadable polls.

    Attributes:
        line: The giving-up line, how long and the last error, for the
            caller to print before it exits 15 or fails.
        error: The last error.
    """

    def __init__(self, line: str, error: Exception) -> None:
        super().__init__(line.strip())
        self.line = line
        self.error = error


_T = TypeVar("_T")


def follow(
    repo: Repository | None,
    read: Callable[[], _T | Pending],
    *,
    subject: str | Callable[[], str],
    interval: float = 15,
    timeout: float | None = 1800,
    quiet: float | None = 60,
    transient: Transient | None = None,
    retried: tuple[type[Exception], ...] = (ForgeError,),
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> _T:
    """Poll *read* until it answers: the one wait on the forge.

    *read* returns the answer, or a [livery.workshop._verdict.Pending][]
    while there is none yet. The follow prints a pending line when its
    state changes and again every *quiet* seconds while it holds
    (``None`` prints on change alone), rests *interval* seconds between
    polls, slower while *repo*'s API budget is low, and waits out a
    spent budget, moving the deadline by the wait. An error of a
    *retried* type is a retry within *transient*'s budget; a run of
    them that spends it raises
    [livery.workshop._verdict.ForgeUnreachable][] with the giving-up
    line. The deadline, *timeout* seconds from the start, raises
    [livery.workshop._verdict.FollowTimedOut][]; ``None`` waits as long
    as the caller's own timeout allows. Without a *repo* the rests are
    plain sleeps. The deadline and the quiet cadence read *clock*, and
    every wait goes through *sleep*, so a caller that passes both
    decides how much time each poll takes.

    Args:
        repo: The repository polled, for its rate budget; None for a
            wait on something that is not a forge.
        read: One poll: the answer, or a pending state.
        subject: What is followed, for the giving-up and timeout
            lines; a callable is asked only when a line needs it.
        interval: Seconds between polls.
        timeout: Seconds until the follow gives up, or None for none.
        quiet: Seconds after which a held pending line prints again.
        transient: The budget for unreadable polls; a fresh one at
            *interval* when None, shared across calls when given.
        retried: The exception types a poll may raise and be retried.
        clock: Seconds from a fixed start; `time.monotonic` when None.
        sleep: What waits between polls; `time.sleep` when None.

    Returns:
        What *read* answered.

    Raises:
        FollowTimedOut: The deadline passed with *read* still pending.
        ForgeUnreachable: *read* raised a retried error past the budget.
    """
    now_of = time.monotonic if clock is None else clock
    pause = time.sleep if sleep is None else sleep
    started = now_of()
    deadline = None if timeout is None else started + timeout
    if transient is None:
        transient = Transient(interval=interval)
    pace = Pace(interval, sleep=pause)
    last = Pending()
    printed_at: float | None = None
    while True:
        try:
            answer = read()
        except RateLimited as exc:
            waited = pace.wait_out(exc)
            if deadline is not None:
                deadline += waited
            continue
        except retried as exc:
            if transient.note(exc):
                words = subject if isinstance(subject, str) else subject()
                raise ForgeUnreachable(transient.giving_up(words), exc) from exc
            pause(interval)
            continue
        transient.reset()
        if not isinstance(answer, Pending):
            return answer
        now = now_of()
        held = (
            quiet is not None and printed_at is not None and now - printed_at >= quiet
        )
        if answer.line and (printed_at is None or answer.state != last.state or held):
            print(answer.line)
            printed_at = now
        last = answer
        if deadline is not None and now >= deadline:
            words = subject if isinstance(subject, str) else subject()
            raise FollowTimedOut(words, timeout or 0.0, answer)
        if repo is not None:
            pace.rest(repo)
        else:
            pause(interval)


@dataclass(frozen=True)
class Verdict:
    """One reading of where a branch's pull request stands.

    Attributes:
        state: A short name: ``merged``, ``in-flight``, ``conflicts``,
            ``disarmed``, ``closed``, ``ci-failed``, ``stalled``,
            ``behind``, ``awaiting-approvals``, ``no-pr``.
        exit_code: The stable code for the state; 0 when nothing is
            wrong (``merged``, ``in-flight``, ``awaiting-approvals``,
            ``no-pr``).
        detail: One sentence for a person, naming the evidence.
        pr_number: The pull request, when one exists.
        watch_sha: Optional commit SHA for `follow_pull_request` to stream CI
            jobs from instead of ``pr.head_sha`` (for example an active
            synthetic batch branch tip ``livery-queue/batch-<id>``).
    """

    state: str
    exit_code: int
    detail: str
    pr_number: int = 0
    watch_sha: str = ""


_GREEN_CONCLUSIONS = ("", "success", "skipped", "neutral")


def elapsed_label(seconds: float) -> str:
    """*seconds* as a person reads a wait: `37s`, `4m12s`, `1h02m`."""
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m{whole % 60:02d}s"
    return f"{whole // 3600}h{whole % 3600 // 60:02d}m"


class JobWatch:
    """The jobs of a head's runs, reported as they move, each line stamped.

    Each report reads every run for the head and the jobs of each,
    prints one line per job whose status or conclusion changed since
    the last report, and under a job that just failed the log's
    failure lines, when the forge already has the log. A report that
    finds nothing moved prints nothing. Every line opens with the time
    since the watch began, so a log read later shows where the minutes
    went; *clock* is the seam a test hands a clock of its own to.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.seen: dict[tuple[str, str], str] = {}
        self._clock = clock
        self._started = clock()

    def stamp(self) -> str:
        """The elapsed time since the watch began, padded for a line's head."""
        return f"  {elapsed_label(self._clock() - self._started):>6}  "

    def report(self, repo: Repository, head_sha: str) -> list[str]:
        """Print and return the lines for what moved since the last report."""
        lines: list[str] = []
        if not head_sha:
            return lines
        for run in repo.checks.runs(head_sha=head_sha):
            for job in repo.checks.jobs(run.id):
                state = job.conclusion or job.status
                key = (run.workflow, job.name)
                if self.seen.get(key) == state:
                    continue
                self.seen[key] = state
                word = {"failure": "failed", "in_progress": "running"}.get(state, state)
                stamp = self.stamp()
                workflow = run.workflow.rsplit("/", 1)[-1]
                lines.append(f"{stamp}{workflow} / {job.name}: {word}")
                if job.conclusion not in _GREEN_CONCLUSIONS:
                    pad = " " * len(stamp)
                    lines += [pad + line for line in _failure_excerpt(repo, job)]
        for line in lines:
            print(line)
        return lines


def _failure_excerpt(repo: Repository, job: Job, *, limit: int = 12) -> list[str]:
    """The failure lines of a job's log, falling back to structured diagnostics.

    When the log is unavailable (a cancelled job that never acquired a
    runner) or carries no failure marks, ``job.failure_reason`` and
    check-run annotations (where supported) surface instead so a watch
    explains the red or cancelled leg inline.
    """
    from livery.workshop._ci_tasks import (
        _format_annotation,
        _read_annotations,
        failure_lines,
    )

    try:
        log = repo.checks.job_log(job.id)
    except ForgeError:
        log = ""
    lines = failure_lines(log, limit=limit) if log else []
    if lines:
        return lines
    fallback: list[str] = []
    if job.failure_reason:
        fallback.append(f"failure reason: {job.failure_reason}")
    for annotation in _read_annotations(repo, job.id):
        fallback.extend(_format_annotation(annotation, indent=""))
    return fallback[:limit]
