"""Small real XML fixtures exercise parsing and the public KPI pipeline."""
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from simeval import kpi
from simeval.criteria import FAIL, evaluate


FIX = Path(__file__).parent / "fixtures" / "run"


@pytest.fixture
def run_dir(tmp_path):
    for source in FIX.iterdir():
        shutil.copyfile(source, tmp_path / source.name)
    return tmp_path


@pytest.mark.parametrize("field", ["timeLoss", "departDelay", "arrival"])
@pytest.mark.parametrize("value", [None, "NaN", "Inf", "-2"])
def test_trip_numeric_evidence_is_required_finite_and_physical(run_dir, field, value):
    path = run_dir / "tripinfo.xml"
    root = ET.parse(path)
    trip = root.find("tripinfo")
    if value is None:
        del trip.attrib[field]
    else:
        trip.set(field, value)
    root.write(path)
    with pytest.raises(ValueError, match=field):
        kpi.compute_kpis(run_dir)


def test_empty_trip_cohort_cannot_be_successful_zero_delay(run_dir):
    (run_dir / "tripinfo.xml").write_text("<tripinfos/>")
    with pytest.raises(ValueError, match="trip|vehicle|cohort"):
        kpi.compute_kpis(run_dir)


def test_missing_ramp_cohort_is_unavailable_not_zero_delay(run_dir):
    path = run_dir / "tripinfo.xml"
    tree = ET.parse(path)
    for trip in list(tree.getroot()):
        if trip.get("id", "").startswith("ramp_"):
            tree.getroot().remove(trip)
    tree.write(path)
    # This case represents a complete run without ramp trips, not dropped evidence.
    stats = ET.parse(run_dir / "stats.xml")
    stats.find("vehicles").set("inserted", str(len(tree.getroot())))
    stats.find("vehicles").set("loaded", str(len(tree.getroot()) + 1))
    stats.write(run_dir / "stats.xml")
    result = kpi.compute_kpis(run_dir)
    assert result["ramp_p95_delay_s"] is None
    assert evaluate({**result, "teleports": 0, "collisions": 0})["verdict"] == FAIL


def test_duplicate_trip_ids_cannot_inflate_the_denominator(run_dir):
    path = run_dir / "tripinfo.xml"
    tree = ET.parse(path)
    tree.getroot().append(ET.fromstring(ET.tostring(tree.find("tripinfo"))))
    tree.write(path)
    with pytest.raises(ValueError, match="duplicate"):
        kpi.compute_kpis(run_dir)


@pytest.mark.parametrize("element,field", [("vehicles", "loaded"), ("vehicles", "inserted"),
    ("vehicles", "waiting"), ("teleports", "total"), ("safety", "collisions")])
@pytest.mark.parametrize("value", [None, "-1", "0.5", "NaN"])
def test_statistics_counts_are_required_nonnegative_integers(run_dir, element, field, value):
    path = run_dir / "stats.xml"
    tree = ET.parse(path)
    if value is None:
        del tree.find(element).attrib[field]
    else:
        tree.find(element).set(field, value)
    tree.write(path)
    with pytest.raises(ValueError, match=field):
        kpi.compute_kpis(run_dir)


@pytest.mark.parametrize("speed,count", [(None, "1"), ("NaN", "1"), ("Inf", "1"),
    ("-1.00", "1"), ("-2", "1"), ("20", "-1"), ("20", "0.5")])
def test_detector_invalid_evidence_cannot_be_dropped_from_average(tmp_path, speed, count):
    path = tmp_path / "e1.xml"
    speed_attr = "" if speed is None else f' speed="{speed}"'
    path.write_text('<detector><interval id="loop_merge_1" begin="0" '
                    f'nVehContrib="{count}"{speed_attr}/></detector>')
    with pytest.raises(ValueError):
        kpi.parse_merge_speed(path)


def test_empty_detector_minus_one_sentinel_remains_legitimate(tmp_path):
    path = tmp_path / "e1.xml"
    path.write_text('<detector><interval id="loop_merge_1" begin="0" '
                    'nVehContrib="0" speed="-1.00"/></detector>')
    assert kpi.parse_merge_speed(path) is None


@pytest.mark.parametrize("value", [None, "NaN", "Inf", "-2", ""])
def test_ssm_bad_measurement_cannot_disappear_as_no_conflict(tmp_path, value):
    path = tmp_path / "ssm.xml"
    attr = "" if value is None else f' value="{value}"'
    path.write_text(f'<SSMLog><conflict><minTTC{attr}/></conflict></SSMLog>')
    with pytest.raises(ValueError):
        kpi.parse_ssm(path)


def test_ssm_missing_measurement_is_not_an_empty_log(tmp_path):
    path = tmp_path / "ssm.xml"
    path.write_text('<SSMLog><conflict/></SSMLog>')
    with pytest.raises(ValueError):
        kpi.parse_ssm(path)


def test_ssm_na_and_incident_conflicts_keep_the_documented_definition(tmp_path):
    path = tmp_path / "ssm.xml"
    path.write_text('<SSMLog><conflict ego="incident_blocker"><minTTC value="0.2"/></conflict>'
                    '<conflict><minTTC value="NA"/></conflict></SSMLog>')
    assert kpi.parse_ssm(path) == 1


@pytest.mark.parametrize("parser", [kpi.parse_stats, kpi.parse_merge_speed,
                                  kpi.parse_ramp_queue, kpi.parse_ssm])
def test_wrong_xml_document_cannot_look_like_no_events(tmp_path, parser):
    path = tmp_path / "wrong.xml"
    path.write_text('<unrelated/>')
    with pytest.raises(ValueError):
        parser(path)
