"""Range-selection reasons must distinguish unprobed directions from observed no-flips."""
from simeval.morris import calibrated_ranges
from simeval.scenario import NOMINAL, PARAMS


def test_missing_boundary_does_not_imply_no_oat_flip():
    oat = {"fixed": [{"param": p, "flip_levels": ["hi"] if p == "sigma" else []}
                     for p in PARAMS]}
    ranges = calibrated_ranges(NOMINAL.canonical(), [], oat=oat)
    assert ranges["sigma"]["rule"] == "full range (OAT verdict flip not bisected)"
    assert ranges["main_demand"]["rule"] == "full range (no verdict flip in one-at-a-time)"
    assert (ranges["sigma"]["lo"], ranges["sigma"]["hi"]) == (0., .9)


def test_no_oat_evidence_has_no_no_flip_claim():
    ranges = calibrated_ranges(NOMINAL.canonical(), [])
    assert all(r["rule"] == "full range (no explored bisection boundary)" for r in ranges.values())


def test_known_boundary_keeps_calibration_even_when_another_direction_is_unprobed():
    boundary = {"param": "ramp_demand", "last_pass": 790, "first_fail": 810}
    oat = {"fixed": [{"param": "ramp_demand", "flip_levels": ["hi"]},
                     {"param": "sigma", "flip_levels": ["hi"]}]}
    ranges = calibrated_ranges(NOMINAL.canonical(), [boundary], oat=oat)
    assert ranges["ramp_demand"]["rule"].startswith("nominal +-")
    assert ranges["sigma"]["rule"] == "full range (OAT verdict flip not bisected)"
