"""regex_fuzzy: the text that the regex matches must make up most of the detected line."""

import asyncio

import cv2
import numpy as np
import pytest
from adare_cv_server.ocr_processing import FuzzyMatcher, OCRProcessor, TextDetector


@pytest.mark.parametrize(
    ('pattern', 'text', 'expected'),
    [
        (r'v\d+ beta', 'v12 beta', True),
        (r'v\d+ beta', 'v12 beta!', True),  # 8 of 9 characters
        (r'v\d+ beta', 'Download v12 beta now', False),
        (r'v(\d+) beta', 'v12 beta', True),  # used to compare only "12"
        (r'v(\d+) beta', 'Download v12 beta now', False),
        (r'.* (now)', 'now', False),  # no match
        (r'.*(now).*', 'now or later', True),
        (r'(foo)(bar)', 'foobar', True),  # used to raise an AttributeError
        (r'(foo)(bar)', 'foobar.', True),
        (r'(foo)(bar)?', 'foo', True),
        (r'(foo|bar)', 'bar', True),
        (r'(?:foo|bar)baz', 'barbaz', True),
        (r'(?P<name>\w+)\.txt', 'report.txt', True),
        (r'(\w+) \1', 'bora bora', True),
        (r'Save|Save as', 'Save as', True),  # the first alternative alone is only half of the line
        (r'(Save|Save as)', 'Save as', True),
        (r'Save|Open', 'Open', True),
        (r'Save|Open', 'Open the file', False),
        (r'(', '(', False),  # invalid
    ],
)
def test_the_whole_match_is_compared(pattern, text, expected):
    assert FuzzyMatcher.regex_fuzzy_match(pattern, text) is expected


def test_a_group_around_the_only_similar_part_is_not_enough():
    """The group is the line, the match is not: nothing but the whole match counts."""
    assert not FuzzyMatcher.regex_fuzzy_match(r'(abc)', 'abc def ghi')


def test_find_text_passes_the_threshold_on():
    line = ('v(\\d+) beta', 'the v12 beta', 'regex_fuzzy', None, None, None)
    assert TextDetector._line_matches(*line, 0.6, False)
    assert not TextDetector._line_matches(*line, 0.7, False)


def test_debug_files_are_written_for_a_text_with_a_slash(tmp_path, monkeypatch):
    async def nothing_found(_screenshot):
        return []

    monkeypatch.setattr(OCRProcessor, 'process_screenshot', nothing_found)
    monkeypatch.setattr(TextDetector, '_debug_output_dir', tmp_path)
    png = cv2.imencode('.png', np.zeros((20, 20, 3), np.uint8))[1].tobytes()
    asyncio.run(TextDetector.find_text('/home/user: 50% ' + 'x' * 300, png))

    names = sorted(path.name[:24] for path in tmp_path.iterdir())
    assert names == ['find_text__home_user_50_'] * 2  # the image and the table
