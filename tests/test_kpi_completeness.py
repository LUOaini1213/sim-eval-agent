"""Complete, hand-computable run evidence cannot be improved by deleting rows."""
import xml.etree.ElementTree as ET

import pytest

from simeval.criteria import FAIL, evaluate
from simeval.kpi import compute_kpis, parse_merge_speed


@pytest.fixture
def complete_run(tmp_path):
    (tmp_path / "tripinfo.xml").write_text(
        '<tripinfos><tripinfo id="main_0.0" arrival="100" timeLoss="0" departDelay="0"/>'
        '<tripinfo id="ramp_0.0" arrival="100" timeLoss="0" departDelay="0"/>'
        '<tripinfo id="ramp_0.1" arrival="100" timeLoss="121" departDelay="0"/></tripinfos>')
    (tmp_path / "stats.xml").write_text(
        '<statistics><vehicles loaded="3" inserted="3" waiting="0"/>'
        '<teleports total="0"/><safety collisions="0"/></statistics>')
    root = ET.Element("detector")
    for begin in range(0, 2100, 60):
        for lane, speed in ((1, 30), (2, 10)):
            ET.SubElement(root, "interval", id=f"loop_merge_{lane}", begin=str(begin),
                          end=str(begin + 60), nVehContrib="10", speed=str(speed))
    ET.ElementTree(root).write(tmp_path / "e1_merge.xml")
    (tmp_path / "e2_ramp.xml").write_text('<detector><interval maxVehicleNumber="0"/></detector>')
    (tmp_path / "ssm.xml").write_text('<SSMLog/>')
    return tmp_path


def test_complete_fixture_has_hand_computed_failure(complete_run):
    result = compute_kpis(complete_run)
    assert result["mean_delay_s"] == 40.33
    assert result["ramp_p95_delay_s"] == 121.0
    assert result["merge_speed_kmh"] == 72.0
    assert evaluate(result)["verdict"] == FAIL


def test_deleting_delayed_trip_cannot_improve_the_verdict(complete_run):
    path = complete_run / "tripinfo.xml"
    tree = ET.parse(path)
    tree.getroot().remove(tree.getroot()[-1])
    tree.write(path)
    with pytest.raises(ValueError, match="inserted|tripinfo"):
        compute_kpis(complete_run)


def test_excluded_incident_still_counts_toward_inserted_total(complete_run):
    path = complete_run / "tripinfo.xml"
    tree = ET.parse(path)
    ET.SubElement(tree.getroot(), "tripinfo", id="incident_blocker", arrival="-1",
                  timeLoss="500", departDelay="0")
    tree.write(path)
    stats = ET.parse(complete_run / "stats.xml")
    stats.find("vehicles").set("loaded", "4")
    stats.find("vehicles").set("inserted", "4")
    stats.write(complete_run / "stats.xml")
    assert compute_kpis(complete_run)["vehicles"] == 3
    tree.getroot().remove(tree.getroot()[-1])
    tree.write(path)
    with pytest.raises(ValueError, match="inserted|tripinfo"):
        compute_kpis(complete_run)


def test_a_run_holding_only_the_incident_vehicle_has_no_delay_to_average(complete_run):
    (complete_run / "tripinfo.xml").write_text(
        '<tripinfos><tripinfo id="incident_blocker" arrival="-1" timeLoss="500" departDelay="0"/></tripinfos>')
    stats = ET.parse(complete_run / "stats.xml")
    stats.find("vehicles").set("loaded", "1")
    stats.find("vehicles").set("inserted", "1")
    stats.write(complete_run / "stats.xml")
    with pytest.raises(ValueError, match="no traveller cohort"):
        compute_kpis(complete_run)


@pytest.mark.parametrize("damage", ["rename_slow_lane", "drop_one_lane", "drop_both_lanes",
    "truncate_end", "duplicate", "shift_end", "shift_begin", "empty"])
def test_production_requires_exact_detector_cells(complete_run, damage):
    path = complete_run / "e1_merge.xml"
    tree = ET.parse(path)
    root = tree.getroot()
    if damage == "rename_slow_lane":
        for row in root:
            if row.get("id") == "loop_merge_2":
                row.set("id", "loop_down_0")
    elif damage == "drop_one_lane":
        root.remove(root[1])
    elif damage == "drop_both_lanes":
        root.remove(root[3])
        root.remove(root[2])
    elif damage == "truncate_end":
        root.remove(root[-1])
        root.remove(root[-1])
    elif damage == "duplicate":
        root.append(ET.fromstring(ET.tostring(root[0])))
    elif damage == "shift_end":
        root[0].set("end", "61")
    elif damage == "shift_begin":
        root[0].set("begin", "1")
    else:
        root.clear()
    tree.write(path)
    with pytest.raises(ValueError, match="detector|interval|loop"):
        compute_kpis(complete_run)


def test_generic_speed_parser_still_allows_mixed_detectors(complete_run):
    path = complete_run / "e1_merge.xml"
    tree = ET.parse(path)
    ET.SubElement(tree.getroot(), "interval", id="loop_down_0", begin="0", end="60",
                  nVehContrib="999", speed="0")
    tree.write(path)
    assert parse_merge_speed(path) == 72.0
    with pytest.raises(ValueError, match="detector|interval|loop"):
        compute_kpis(complete_run)
