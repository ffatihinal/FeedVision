"""
FeedVision — motion_calc.py testleri (bilinen giriş/çıkış çiftleri + sınır
değerler). Dosya-IO yok, saf matematik — fixture gerekmiyor.

Beklenen sayılar main.c sabitleriyle (STEP_MIN_DELAY_US=20, STEP_MAX_DELAY_US=
60000, STEP_RAMP_START_DELAY_US=2000) ve STEPS_PER_REV=3200 ile elle/python
ile önceden hesaplanıp buraya sabit olarak gömüldü (23-09-2026).
"""

import pytest

import motion_calc


class TestMmPerStep:
    def test_known_value_screw_5mm(self):
        assert motion_calc.mm_per_step(5.0) == pytest.approx(0.0015625)

    def test_scales_linearly_with_lead(self):
        assert motion_calc.mm_per_step(10.0) == pytest.approx(2 * motion_calc.mm_per_step(5.0))


def _step(speed=1.0, distance=50.0, accel=0.0, lead=5.0):
    return motion_calc.compute_step_command(speed_mms=speed, distance_mm=distance, accel_mms2=accel, screw_lead_mm=lead)


class TestComputeStepCommand:
    def test_known_pair_speed5_distance100_accel10(self):
        result = _step(speed=5.0, distance=100.0, accel=10.0)
        assert result["steps"] == 64000
        assert result["delay_us"] == 312
        assert result["accel_steps"] == 780

    def test_speed_below_jumpstart_has_zero_accel_steps(self):
        # v_jumpstart = 0.78125 mm/s (5 mm vida)
        result = _step(speed=0.5, accel=50.0)
        assert result["steps"] == 32000
        assert result["delay_us"] == 3125
        assert result["accel_steps"] == 0

    @pytest.mark.parametrize("accel", [0.0, -1.0])
    def test_non_positive_accel_means_no_ramp(self, accel):
        assert _step(speed=5.0, accel=accel)["accel_steps"] == 0

    def test_accel_steps_clamped_to_half_of_steps(self):
        result = _step(speed=5.0, distance=0.1, accel=0.001)
        assert result["accel_steps"] <= result["steps"] // 2

    def test_speed_boundaries(self):
        min_speed = 1_000_000 * 0.0015625 / motion_calc.STEP_MAX_DELAY_US
        assert _step(speed=min_speed, distance=10.0)["delay_us"] == 60000
        assert _step(speed=20.0)["delay_us"] == 78

    @pytest.mark.parametrize("speed,message", [(0.01, "aralığın dışında"), (100.0, "en fazla 20")])
    def test_speed_outside_range_rejected(self, speed, message):
        with pytest.raises(ValueError, match=message):
            _step(speed=speed, distance=10.0)

    @pytest.mark.parametrize("speed", [0.0, -5.0])
    def test_non_positive_speed_rejected(self, speed):
        with pytest.raises(ValueError, match="Hız"):
            _step(speed=speed)

    @pytest.mark.parametrize("distance", [0.0, -1.0])
    def test_non_positive_distance_rejected(self, distance):
        with pytest.raises(ValueError, match="Mesafe"):
            _step(distance=distance)

    def test_zero_lead_rejected(self):
        with pytest.raises(ValueError, match="Vida adımı"):
            _step(lead=0.0)

    def test_tiny_distance_rejected_when_below_one_microstep(self):
        with pytest.raises(ValueError, match="çok küçük"):
            _step(distance=0.0001)

    def test_speed_pct_of_max(self):
        assert _step(speed=2.0)["speed_pct_of_max"] == pytest.approx(10.0)
        assert _step(speed=20.0)["speed_pct_of_max"] == pytest.approx(100.0)


class TestComputeDcDuty:
    def test_known_pair_defaults(self):
        # D_wheel_dc=52, D_rod=10, RPM_MAX_NOLOAD=100 -> duty(10)=1.923 -> round 2
        result = motion_calc.compute_dc_duty(rpm_rod=10.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)
        assert result["duty"] == 2
        assert result["duty_exact"] == pytest.approx(1.9230769230769231)

    def test_known_pair_duty_exactly_10(self):
        result = motion_calc.compute_dc_duty(rpm_rod=52.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)
        assert result["duty"] == 10

    def test_max_reachable_rpm_gives_duty_100(self):
        result = motion_calc.compute_dc_duty(rpm_rod=520.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)
        assert result["duty"] == 100

    def test_rpm_above_max_reachable_rejected(self):
        # duty(525)=100.96 -> round 101 (521'de round 100'e iniyor, sınırda
        # kalıyor — gerçek "reddedilir" davranışını görmek için biraz daha yüksek).
        with pytest.raises(ValueError, match="aralığın dışında"):
            motion_calc.compute_dc_duty(rpm_rod=525.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)

    def test_rpm_giving_duty_below_one_rejected(self):
        # duty(1)=0.192 -> round 0 -> reddedilmeli (<1)
        with pytest.raises(ValueError, match="minimumun altında"):
            motion_calc.compute_dc_duty(rpm_rod=1.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)

    def test_zero_rpm_rejected(self):
        with pytest.raises(ValueError, match="RPM"):
            motion_calc.compute_dc_duty(rpm_rod=0.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)

    def test_negative_rpm_rejected(self):
        with pytest.raises(ValueError, match="RPM"):
            motion_calc.compute_dc_duty(rpm_rod=-10.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)

    def test_zero_wheel_diameter_rejected(self):
        with pytest.raises(ValueError, match="DC teker çapı"):
            motion_calc.compute_dc_duty(rpm_rod=10.0, d_wheel_dc_mm=0.0, d_rod_mm=10.0, rpm_max_noload=100.0)

    def test_zero_rod_diameter_rejected(self):
        with pytest.raises(ValueError, match="çubuğu çapı"):
            motion_calc.compute_dc_duty(rpm_rod=10.0, d_wheel_dc_mm=52.0, d_rod_mm=0.0, rpm_max_noload=100.0)

    def test_zero_rpm_max_noload_rejected(self):
        with pytest.raises(ValueError, match="RPM_MAX_NOLOAD"):
            motion_calc.compute_dc_duty(rpm_rod=10.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=0.0)

    def test_larger_rpm_max_noload_lowers_required_duty(self):
        lo = motion_calc.compute_dc_duty(rpm_rod=50.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=100.0)
        hi = motion_calc.compute_dc_duty(rpm_rod=50.0, d_wheel_dc_mm=52.0, d_rod_mm=10.0, rpm_max_noload=200.0)
        assert hi["duty_exact"] < lo["duty_exact"]


class TestConstantsConsistency:
    def test_steps_per_rev_matches_driver_dip(self):
        # DM556 etiketi: SW5=ON,SW6=ON,SW7=OFF,SW8=ON = 3200 darbe/tur
        assert motion_calc.STEPS_PER_REV == 3200

    def test_jumpstart_speed(self):
        v = motion_calc.mm_per_step(5.0) * 1_000_000 / motion_calc.STEP_RAMP_START_DELAY_US
        assert v == pytest.approx(0.78125)
