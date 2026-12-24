"""Tests for parsing HomeVolt EMS data."""

from homevolt.homevolt import _sum_phase_power


def test_sum_phase_power_ignores_unavailable_phase_values() -> None:
    """Unavailable phase readings should not make the full update fail."""
    assert _sum_phase_power([{"power": 120}, {"power": None}, {}, {"power": -20}]) == 100


def _ems_payload(sensors: list[dict]) -> dict:
    phases = {"l1": 2300, "l2": 2300, "l3": 2300}
    ems = {
        "ecu_id": 145342996919912,
        "ems_voltage": {**phases, "l1_l2": 4000, "l2_l3": 4000, "l3_l1": 4000},
        "ems_current": {"l1": 1, "l2": 1, "l3": 1},
        "ems_data": {"sys_temp": 300, "power": 0, "frequency": 50, "soc_avg": 5000},
        "ems_aggregate": {"imported_kwh": 1, "exported_kwh": 1},
        "ems_prediction": {
            "avail_ch_pwr": 0,
            "avail_di_pwr": 0,
            "avail_ch_energy": 0,
            "avail_di_energy": 0,
        },
    }
    return {"ems": [ems], "sensors": sensors}


def _ct(function: str, sensor_type: str, euid: str, power: int) -> dict:
    return {
        "function": function,
        "sensor_type": sensor_type,
        "euid": euid,
        "available": True,
        "energy_imported": 1.0,
        "energy_exported": 2.0,
        "phase": [{"power": power, "voltage": 230, "amp": 1}],
    }


def test_two_pulse_ct_clamps_keep_separate_sensors() -> None:
    """Grid and solar clamps of the same hardware type must not collide."""
    from homevolt.homevolt import Homevolt

    hv = Homevolt.__new__(Homevolt)
    hv._parse_ems_data(
        _ems_payload(
            [
                _ct("grid", "pulse_ct", "a46dd4fffee4c540", -3920),
                _ct("solar", "pulse_ct", "3c2ef5fffe2fe561", 0),
                _ct("load", "virtual", "0000000000000000", 500),
            ]
        )
    )

    assert hv.sensors["Power grid"].value == -3920
    assert hv.sensors["Power grid"].device_identifier == "a46dd4fffee4c540"
    assert hv.sensors["Power solar"].value == 0
    assert hv.sensors["Power load"].value == 500
    assert "Power pulse_ct" not in hv.sensors
    assert "Power virtual" not in hv.sensors


def test_old_firmware_type_keys_unchanged() -> None:
    """Older firmware sends only type, which stays the key."""
    from homevolt.homevolt import Homevolt

    hv = Homevolt.__new__(Homevolt)
    sensor = _ct("", "", "a46dd4fffee4c540", 100)
    del sensor["function"], sensor["sensor_type"]
    sensor["type"] = "grid"
    hv._parse_ems_data(_ems_payload([sensor]))

    assert hv.sensors["Power grid"].value == 100


def test_ems_frequency_and_current_scaled() -> None:
    """The EMS reports frequency in mHz and phase current in centiamps."""
    from homevolt.homevolt import Homevolt

    payload = _ems_payload([])
    payload["ems"][0]["ems_data"]["frequency"] = 49987
    payload["ems"][0]["ems_current"] = {"l1": 139, "l2": 140, "l3": 141}
    hv = Homevolt.__new__(Homevolt)
    hv._parse_ems_data(payload)

    assert hv.sensors["Frequency"].value == 49.987
    assert hv.sensors["L1 Current"].value == 1.39
    assert hv.sensors["L2 Current"].value == 1.4
    assert hv.sensors["L3 Current"].value == 1.41
