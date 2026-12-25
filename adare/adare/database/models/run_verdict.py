"""The overall verdict of an experiment run, from its test events and its experiment's tests.

One function serves both ``ExperimentRun.result_status`` (one run, through its loaded
relationships) and :func:`adare.database.api.run_results.load_result_statuses` (many
runs from a few batched queries), so the two can never disagree.
"""

from collections.abc import Iterable

from adarelib.constants import StatusEnum

# What makes two test rows the same test: the name and the global testfunction id. Not the
# row id: a reload with other parameters gives a test a new row, and the runs from before
# must not lose the test they did run.
TestKey = tuple[str, str]


def test_key(test) -> TestKey | None:
    """Key of an ``AbstractTest`` row; None for an event without one."""
    return (test.name, test.testfunction_id) if test is not None else None


def tests_not_run(ran: Iterable[TestKey | None], expected_tests: Iterable[TestKey]) -> list[TestKey]:
    """The declared tests without any event in the run."""
    ran = set(ran)
    return [key for key in expected_tests if key not in ran]


def compute_result_status(
    tests: Iterable[tuple[bool | None, TestKey | None, str | None]], expected_tests: Iterable[TestKey]
) -> StatusEnum:
    """Verdict of a run whose experiment exists.

    Args:
        tests: One ``(success, key of the test, result_status_id)`` per test event of the run;
            ``result_status_id`` is None for a test without a stored result.
        expected_tests: Keys of the tests the experiment declares.
    """
    tests = list(tests)
    # Precedence: FAILED > INCONCLUSIVE > TEST_MISSING > WARNING > SUCCESS.
    # Failures take priority over missing tests: a failed test stops execution early,
    # so the tests after it are expected to be missing. INCONCLUSIVE outranks a missing
    # test: an absence that could not be proven is the more important thing to report.
    saw_warning = False
    saw_inconclusive = False
    for success, _key, status_id in tests:
        if success is False:
            return StatusEnum.FAILED
        if status_id is not None:
            status = int(status_id)
            # WARNING is pass-with-warning: it must not be treated as a failure (see TestResult.warning).
            if status == StatusEnum.WARNING:
                saw_warning = True
            elif status == StatusEnum.INCONCLUSIVE:
                saw_inconclusive = True
            elif status != StatusEnum.SUCCESS:
                return StatusEnum.FAILED
    if saw_inconclusive:
        return StatusEnum.INCONCLUSIVE

    if tests_not_run((key for _success, key, _status_id in tests), expected_tests):
        return StatusEnum.TEST_MISSING

    # All tests passed; surface WARNING distinctly (still a passing verdict).
    return StatusEnum.WARNING if saw_warning else StatusEnum.SUCCESS
