from msi_laptop_control_center.hw.base import FanMode, ShiftMode
from msi_laptop_control_center.hw.ec_map import (
    EC_MAPS,
    GENERIC_READ_ONLY,
    KATANA_15_B13V,
    capabilities_from_map,
    find_map,
)
from msi_laptop_control_center.hw.safety import validate_curve


def test_find_katana_by_firmware():
    assert find_map("1585EMS1.109") is KATANA_15_B13V
    assert find_map("1585ems1.115 ") is KATANA_15_B13V
    assert find_map("1585EMS2.1") is KATANA_15_B13V
    assert find_map("17L5EMS1.111") is None
    # review: msi-ec allow-lists "1585EMS1.1"/"1585EMS2.1" only; other major builds are unknown
    assert find_map("1585EMS1.209") is None
    assert find_map("1585EMS1") is None
    assert find_map("1585EMS3.100") is None
    assert find_map("") is None
    assert find_map(None) is None


def test_katana_register_values():
    m = KATANA_15_B13V
    assert m.shift_mode_addr == 0xD2 and m.fan_mode_addr == 0xD4
    assert m.shift_recipes[ShiftMode.PERFORMANCE].shift_value == 0xC4
    assert m.shift_recipes[ShiftMode.ECO].shift_value == 0xC2
    assert m.shift_recipes[ShiftMode.ECO].super_battery
    assert m.fan_mode_values[FanMode.AUTO] == 0x0D
    assert m.fan_mode_values[FanMode.SILENT] == 0x1D
    assert m.fan_mode_values[FanMode.ADVANCED] == 0x8D
    assert (m.cooler_boost.address, m.cooler_boost.bit) == (0x98, 7)
    assert m.charge_control_addr == 0xD7
    assert (m.cpu.temp_addr, m.gpu.temp_addr) == (0x68, 0x80)
    assert (m.cpu.duty_addr, m.gpu.duty_addr) == (0x71, 0x89)


def test_shift_decode():
    m = KATANA_15_B13V
    assert m.shift_mode_from_raw(0xC4, 0x0D) is ShiftMode.PERFORMANCE
    assert m.shift_mode_from_raw(0xC1, 0x0D) is ShiftMode.BALANCED
    assert m.shift_mode_from_raw(0xC1, 0x8D) is ShiftMode.BALANCED
    assert m.shift_mode_from_raw(0xC1, 0x1D) is ShiftMode.SILENT
    assert m.shift_mode_from_raw(0xC2, 0x0D) is ShiftMode.ECO
    assert m.shift_mode_from_raw(0xC0, 0x0D) is ShiftMode.BALANCED  # alias
    assert m.shift_mode_from_raw(0x00, 0x0D) is None
    assert m.fan_mode_from_raw(0x42) is None


def test_maps_are_consistent():
    for m in EC_MAPS:
        used = []
        for fan in (m.cpu, m.gpu):
            used += [fan.temp_addr, fan.duty_addr]
            if fan.rpm_addr is not None:
                used += [fan.rpm_addr, fan.rpm_addr + 1]
            if fan.curve:
                used += list(fan.curve.speed_addrs) + list(fan.curve.temp_addrs)
                used += list(fan.curve.down_temp_addrs or ())
                assert fan.curve.points == m.curve_points
        assert all(0 <= a <= 0xFF for a in used)
        assert len(used) == len(set(used)), "overlapping registers"
        assert all(len(p) == 10 and p[8] == '.' for p in m.fw_prefixes)
        assert len(set(m.fan_mode_values.values())) == len(m.fan_mode_values)
        if m.factory_curve:
            caps = capabilities_from_map(m, can_write=True)
            validate_curve(caps, m.factory_curve)
        assert m.unverified  # every map must state what is unverified


def test_capabilities_from_map():
    caps = capabilities_from_map(KATANA_15_B13V, can_write=False)
    assert caps.curve_points == 7 and caps.max_fan_pct == 130
    assert set(caps.shift_modes) == set(ShiftMode)
    assert FanMode.BASIC not in caps.fan_modes
    assert caps.has_cooler_boost and caps.has_battery_threshold
    assert not caps.can_write
    generic = capabilities_from_map(GENERIC_READ_ONLY, can_write=True)
    assert generic.shift_modes == () and generic.curve_points == 0
