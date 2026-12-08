"""The LongMemEval run's analysis (NeurIPS Subtask 21): the exact
interval, the power, the pre-registered rule and the calibration's
threshold."""
import json

import pytest
from scipy.stats import binomtest

from benchmarks.shared_memory import lme_analysis as la
from benchmarks.shared_memory import lme_schedule


@pytest.mark.parametrize("b,c", [(9, 1), (12, 3), (15, 5), (10, 10),
                                 (3, 0), (0, 4), (21, 9)])
def test_the_interval_agrees_with_the_exact_mcnemar_test(b, c):
    lo, hi = la.exact_interval(b, c, 210)
    p = binomtest(b, b + c, 0.5).pvalue
    assert (lo > 0 or hi < 0) == (p < 0.05)
    assert lo <= (b - c) / 210 <= hi


def test_no_discordant_question_gives_zero():
    assert la.exact_interval(0, 0, 210) == (0.0, 0.0)
    assert la.paired({1: True, 2: False}, {1: True, 2: False})["mean"] == 0


def test_power_reproduces_step_1s_table():
    assert la.power(120, 0.16, 0.06) == pytest.approx(0.58, abs=0.01)
    assert la.power(210, 0.16, 0.06) == pytest.approx(0.86, abs=0.01)
    assert la.power(240, 0.16, 0.06) == pytest.approx(0.90, abs=0.01)


def _cell(cell, h, labels, lost=None, leak=None, digest="d", block=None):
    results = []
    for t, v in labels.items():
        results.append({
            "trial": t, "question_id": f"q{t}", "question_type":
            "multi-session", "answer": "yes" if v else "no",
            "failure": None, "stored": {"digest": digest},
            "measures": {"block_sha256": (block or {}).get(t, f"b{t}"),
                         "evidence_lost": bool((lost or {}).get(t)),
                         "evidence_in_block": not (lost or {}).get(t),
                         "leak": bool((leak or {}).get(t))}})
    return {"format": "lme-results/1", "cell": cell, "h": h,
            "complete": True, "failed_trials": [], "results": results}


def _world(n=210, wins=20, losses=2, h0_disc=(2, 2), leak=None,
           block=None):
    """Cells and labels: at H = 2 the kernel wins ``wins`` questions and
    loses ``losses``; at H = 0 ``h0_disc`` discordant each way."""
    k0 = {t: t % 2 == 0 for t in range(n)}
    r0 = dict(k0)
    for t in range(h0_disc[0]):
        k0[t], r0[t] = True, False
    for t in range(h0_disc[0], sum(h0_disc)):
        k0[t], r0[t] = False, True
    k2 = {t: False for t in range(n)}
    r2 = dict(k2)
    for t in range(wins):
        k2[t] = True
    for t in range(wins, wins + losses):
        r2[t] = True
    lost_r = {t: True for t in range(wins)}
    cells = {"kernel_h0": _cell("kernel", 0, k0, leak=leak),
             "replicated_h0": _cell("replicated", 0, r0, block=block),
             "kernel_h2": _cell("kernel", 2, k2),
             "replicated_h2": _cell("replicated", 2, r2, lost=lost_r)}
    labels = {"kernel_h0": k0, "replicated_h0": r0, "kernel_h2": k2,
              "replicated_h2": r2}
    return cells, labels


def test_supported():
    out = la.rule(*_world())
    assert out["outcome"] == "SUPPORTED", out


def test_mixed_when_the_difference_is_small():
    out = la.rule(*_world(wins=9, losses=2))  # +0.033, below +0.05
    assert out["outcome"] == "MIXED" and not out["clauses"]["b"]


def test_not_supported_on_a_leak_or_an_untraced_block():
    out = la.rule(*_world(leak={5: True}))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["e"]
    out = la.rule(*_world(block={3: "other"}))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["f"]
    assert out["h0_block_tie"]["untraced"] == [3]
    out = la.rule(*_world(wins=2, losses=3))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["d"]


def test_a_block_difference_with_different_rows_is_traced():
    cells, labels = _world(block={3: "other"})
    cells["replicated_h0"]["results"][3]["stored"]["digest"] = "x"
    out = la.rule(cells, labels)
    assert out["h0_block_tie"]["traced"] == [3]
    assert out["outcome"] == "SUPPORTED"


def test_an_incomplete_cell_is_refused():
    cells, labels = _world()
    cells["kernel_h2"]["complete"] = False
    with pytest.raises(ValueError):
        la.rule(cells, labels)


def _calibration(acc_m, acc_n, reach, n=40):
    k = {t: t < acc_m * n for t in range(n)}
    m = {t: t < acc_n * n for t in range(n)}
    lost = {t: t >= reach * n for t in range(n)}
    kernel = _cell("kernel", 0, k, lost=lost)
    nomem = _cell("no_memory", 0, m)
    for body in (kernel, nomem):
        body["role"] = "calibration"
    return kernel, nomem, k, m


def test_the_calibration_goes_on_or_stops():
    out = la.calibration(*_calibration(0.6, 0.2, 0.75), s=33 / 210)
    assert out["decision"] == "GO ON"
    assert out["g"] == pytest.approx(0.4) and out["f"] == 0.75
    assert out["gap"] == pytest.approx(33 / 210 * 0.4)
    assert 0 < out["power"]["210"] < out["power"]["240"] < 1
    assert la.calibration(*_calibration(0.4, 0.2, 0.9),
                          s=0.157)["decision"] == "STOP"
    assert la.calibration(*_calibration(0.8, 0.2, 0.45),
                          s=0.157)["decision"] == "STOP"


def test_s_is_the_committed_schedules():
    schedule = json.loads(lme_schedule.PATH.read_text())
    assert la.s_share(schedule) == (33, 210)
