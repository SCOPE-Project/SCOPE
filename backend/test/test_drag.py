"""Atmospheric drag in the numerical propagator."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

backend_path = Path(__file__).resolve().parent.parent
if str(backend_path) not in sys.path:
    sys.path.insert(0, str(backend_path))

from core.astrodynamics import SatelliteStateInputDefinition, generate_satellite_states
from core.models.assets import DEFAULT_DRAG_PROPERTIES, DragProperties, SatelliteInformation
from core.orbit_engine.orekit_setup import setup_orekit_environment
from core.orbit_engine.propagator_builder import build_satellite_propagator, propagate_satellite

EPOCH = datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc)


def _satellite(altitude_m: float = 300_000.0) -> SatelliteInformation:
    definition = SatelliteStateInputDefinition("Sat", altitude_m, 0.0001, 96.0, 0.0)
    state = generate_satellite_states(EPOCH, [definition])["Sat"]
    return SatelliteInformation("Sat", state.position_m, state.velocity_m_s, EPOCH)


def _mean_sma_loss_m(drag: DragProperties | None, hours: int = 24) -> float:
    """Loss of semi-major axis over the run, averaged over one orbit at each end."""
    setup_orekit_environment()
    propagator, _ = build_satellite_propagator(_satellite(), drag_properties=drag)
    ephemeris = propagate_satellite(propagator, EPOCH, EPOCH + timedelta(hours=hours))

    def mean_sma(first_second: float) -> float:
        samples = [
            ephemeris.propagate(ephemeris.getMinDate().shiftedBy(float(first_second + 30 * i))).getOrbit().getA()
            for i in range(181)
        ]
        return sum(samples) / len(samples)

    return mean_sma(0.0) - mean_sma(hours * 3600.0 - 5430.0)


def test_drag_lowers_the_orbit_and_can_be_switched_off():
    assert abs(_mean_sma_loss_m(None)) < 100.0
    # A few hundred metres to a few kilometres per day are plausible at 300 km.
    assert 300.0 < _mean_sma_loss_m(DEFAULT_DRAG_PROPERTIES) < 6_000.0


def test_drag_grows_with_the_area_to_mass_ratio():
    small = _mean_sma_loss_m(DragProperties(100.0, 0.25, 2.2), hours=12)
    large = _mean_sma_loss_m(DragProperties(100.0, 0.5, 2.2), hours=12)
    assert large == pytest.approx(2 * small, rel=0.15)


@pytest.mark.parametrize("start_after_days", [0, 200])
def test_reentry_before_window_end_gives_a_clear_error(start_after_days):
    """Also covers a planning window that starts long after the re-entry."""
    setup_orekit_environment()
    propagator, _ = build_satellite_propagator(_satellite(altitude_m=180_000.0))
    start = EPOCH + timedelta(days=start_after_days)
    with pytest.raises(ValueError, match="re-enters the atmosphere"):
        propagate_satellite(propagator, start, start + timedelta(days=30))


def test_engine_uses_the_drag_values_of_the_satellite(monkeypatch):
    from core.models.assets import GroundStationInformation, TimeInterval
    from core.orbit_engine import orekit_engine

    used = []
    real_builder = orekit_engine.build_satellite_propagator

    def spy(satellite_info, drag_properties, **other_forces):
        used.append(drag_properties)
        return real_builder(satellite_info=satellite_info, drag_properties=drag_properties, **other_forces)

    monkeypatch.setattr(orekit_engine, "build_satellite_propagator", spy)
    own, other = _satellite(), _satellite()
    own.name, own.drag = "Own", DragProperties(50.0, 0.1, 2.4)
    station = [GroundStationInformation("GS", 78.23, 15.39, 5.0)]
    window = TimeInterval(EPOCH, EPOCH + timedelta(minutes=10))

    orekit_engine.run_orekit_engine("a", [own, other], station, window)
    orekit_engine.run_orekit_engine("b", [own], station, window, default_drag_properties=None)
    assert used == [own.drag, DEFAULT_DRAG_PROPERTIES, None]


def test_drag_properties_must_be_positive():
    with pytest.raises(ValueError):
        DragProperties(mass_kg=0.0)


def test_passes_do_not_depend_on_the_window_start():
    """With drag, the way to the window start is a separate leg; passes must stay the same."""
    from core.models.assets import GroundStationInformation, TimeInterval
    from core.orbit_engine.orekit_engine import run_orekit_engine

    station = [GroundStationInformation("GS", 78.23, 15.39, 5.0)]
    later, end = EPOCH + timedelta(hours=8), EPOCH + timedelta(hours=16)
    full = run_orekit_engine("a", [_satellite()], station, TimeInterval(EPOCH, end)).overpass_blocks
    part = run_orekit_engine("b", [_satellite()], station, TimeInterval(later, end)).overpass_blocks
    expected = [pass_ for pass_ in full if pass_.start_time > later]

    assert len(part) == len(expected) > 0
    for a, b in zip(part, expected):
        assert abs((a.start_time - b.start_time).total_seconds()) < 0.1
        assert abs((a.end_time - b.end_time).total_seconds()) < 0.1
