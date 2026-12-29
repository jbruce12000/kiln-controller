"""setSlope() backs the editable slope column of the schedule table. it is
extracted from the real file and executed with quickjs."""

import json
import os

import pytest

quickjs = pytest.importorskip("quickjs")

from test_frontend_schedule_generator import extract

JS_PATH = os.path.join(
    os.path.dirname(__file__), "..", "public", "assets", "js", "kiln-controller.js"
)
# 100 degrees/hour, a one hour hold, then 200 degrees/hour down
DATA = [[0, 20], [21600, 620], [25200, 620], [32400, 220]]


def set_slope(row, per_hour):
    context = quickjs.Context()
    context.eval(extract(open(JS_PATH).read(), r"\nfunction setSlope\("))
    call = "JSON.stringify(setSlope(%s, %d, %s / 3600))" % (json.dumps(DATA), row, per_hour)
    return json.loads(context.eval(call))


def test_later_points_move_along():
    assert set_slope(1, 200) == [[0, 20], [10800, 620], [14400, 620], [21600, 220]]


def test_cooling_slope_is_entered_as_shown():
    assert set_slope(3, 100) == DATA[:3] + [[39600, 220]]


@pytest.mark.parametrize("row,slope", [(0, 100), (2, 100), (1, 0), (1, -5), (1, "NaN")])
def test_unusable_slope_is_refused(row, slope):
    assert set_slope(row, slope) is None
