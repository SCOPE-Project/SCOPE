"""Gravity field, third bodies and solar radiation pressure in the numerical propagator."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

backend_path = Path(__file__).resolve().parent.parent
if str(backend_path) not in sys.path:
    sys.path.insert(0, str(backend_path))

from core.astrodynamics import SatelliteStateInputDefinition, generate_satellite_states
from core.models.assets import (
    DEFAULT_DRAG_PROPERTIES,
    DEFAULT_SRP_PROPERTIES,
    DragProperties,
    SatelliteInformation,
    SolarRadiationProperties,
)
from core.orbit_engine.orekit_setup import setup_orekit_environment
from core.orbit_engine.propagator_builder import build_satellite_propagator, propagate_satellite

EPOCH = datetime(2026, 9, 13, 18, 0, tzinfo=timezone.utc)

# Solar radiation pressure at 1 AU [N/m^2]: solar constant / speed of light.
SOLAR_PRESSURE_1AU = 1361.0 / 299_792_458.0


@pytest.fixture(scope="module", autouse=True)
def orekit():
    setup_orekit_environment()


def _satellite(altitude_m: float = 500_000.0) -> SatelliteInformation:
    definition = SatelliteStateInputDefinition("Sat", altitude_m, 0.0001, 97.4, 0.0)
    state = generate_satellite_states(EPOCH, [definition])["Sat"]
    return SatelliteInformation("Sat", state.position_m, state.velocity_m_s, EPOCH)


def _force_names(propagator) -> list[str]:
    return [force.getClass().getSimpleName() for force in propagator.getAllForceModels()]


def _position_after_one_day(**forces):
    propagator, frame = build_satellite_propagator(_satellite(), drag_properties=None, **forces)
    ephemeris = propagate_satellite(propagator, EPOCH, EPOCH + timedelta(days=1))
    return ephemeris.propagate(ephemeris.getMaxDate()).getPosition(frame)


# ---------------------------------------------------------------------------
# Force model composition
def test_default_force_model_has_all_perturbations():
    propagator, _ = build_satellite_propagator(_satellite())
    names = _force_names(propagator)
    assert names.count("ThirdBodyAttraction") == 2  # Sun and Moon
    for name in ("NewtonianAttraction", "HolmesFeatherstoneAttractionModel",
                 "SolarRadiationPressure", "DragForce"):
        assert name in names
    assert "J2OnlyPerturbation" not in names


def test_every_perturbation_can_be_switched_off():
    propagator, _ = build_satellite_propagator(
        _satellite(), drag_properties=None, srp_properties=None,
        gravity_field_degree=None, third_body=False,
    )
    assert sorted(_force_names(propagator)) == ["J2OnlyPerturbation", "NewtonianAttraction"]


def test_gravity_field_has_the_requested_degree_and_order():
    from core.orbit_engine.propagator_builder import _load_gravity_field

    provider = _load_gravity_field(20)
    assert (provider.getMaxDegree(), provider.getMaxOrder()) == (20, 20)


def test_gravity_field_degree_must_be_at_least_two():
    with pytest.raises(ValueError, match="degree"):
        build_satellite_propagator(_satellite(), gravity_field_degree=1)


@pytest.mark.parametrize("drag, own_drag, expected_kg", [
    (DragProperties(40.0, 0.2, 2.2), None, 40.0),
    (None, DragProperties(60.0, 0.2, 2.2), 60.0),
    (None, None, DEFAULT_DRAG_PROPERTIES.mass_kg),
])
def test_mass_is_set_even_when_drag_is_off(drag, own_drag, expected_kg):
    """SRP divides by the mass, so Orekit's 1000 kg default must never be used."""
    satellite = _satellite()
    satellite.drag = own_drag
    propagator, _ = build_satellite_propagator(satellite, drag_properties=drag)
    assert propagator.getInitialState().getMass() == expected_kg


# ---------------------------------------------------------------------------
# Accelerations at a single state
def _state_on_sun_line(towards_sun: bool, mass_kg: float = 100.0):
    """A 300 km state on the Earth-Sun line, on the day side or in the umbra."""
    from orekit_jpype.pyhelpers import datetime_to_absolutedate
    from org.hipparchus.geometry.euclidean.threed import Vector3D
    from org.orekit.bodies import CelestialBodyFactory
    from org.orekit.frames import FramesFactory
    from org.orekit.orbits import CartesianOrbit
    from org.orekit.propagation import SpacecraftState
    from org.orekit.utils import PVCoordinates

    from core.astrodynamics.constants import Constants

    date = datetime_to_absolutedate(EPOCH)
    gcrf = FramesFactory.getGCRF()
    sun_direction = CelestialBodyFactory.getSun().getPosition(date, gcrf).normalize()
    radius = Constants.R_E + 300_000.0
    position = sun_direction.scalarMultiply(radius if towards_sun else -radius)
    velocity = Vector3D.crossProduct(Vector3D.PLUS_K, position).normalize().scalarMultiply(7_726.0)
    orbit = CartesianOrbit(PVCoordinates(position, velocity), gcrf, date, Constants.MU_E)
    return SpacecraftState(orbit).withMass(mass_kg)


def _acceleration(propagator, force_class: str, state) -> float:
    force = next(f for f in propagator.getAllForceModels() if f.getClass().getSimpleName() == force_class)
    return force.acceleration(state, force.getParameters(state.getDate())).getNorm()


def test_srp_acceleration_matches_the_cannonball_formula_in_sunlight():
    srp = SolarRadiationProperties(cross_section_m2=2.0, reflectivity_coefficient=1.8)
    propagator, _ = build_satellite_propagator(_satellite(), srp_properties=srp)
    expected = SOLAR_PRESSURE_1AU * 1.8 * 2.0 / 100.0  # Earth-Sun distance varies by +-1.7 %
    assert _acceleration(propagator, "SolarRadiationPressure", _state_on_sun_line(True)) == pytest.approx(
        expected, rel=0.04
    )


def test_srp_is_zero_in_the_earth_shadow():
    propagator, _ = build_satellite_propagator(_satellite())
    assert _acceleration(propagator, "SolarRadiationPressure", _state_on_sun_line(False)) == 0.0


def test_third_body_accelerations_have_the_expected_size():
    """Tidal accelerations in LEO: about 5e-7 m/s^2 from the Sun and 1e-6 m/s^2 from the Moon."""
    propagator, _ = build_satellite_propagator(_satellite())
    state = _state_on_sun_line(True)
    accelerations = sorted(
        force.acceleration(state, force.getParameters(state.getDate())).getNorm()
        for force in propagator.getAllForceModels()
        if force.getClass().getSimpleName() == "ThirdBodyAttraction"
    )
    assert 1e-7 < accelerations[0] < 2e-6
    assert 1e-7 < accelerations[1] < 2e-6


def test_gravity_field_excludes_the_central_term():
    """The central attraction comes from NewtonianAttraction; counting it twice would be fatal."""
    propagator, _ = build_satellite_propagator(_satellite())
    # J2 dominates the non-central part: about 1e-2 m/s^2 in LEO, against 9 m/s^2 in total.
    assert 1e-3 < _acceleration(propagator, "HolmesFeatherstoneAttractionModel", _state_on_sun_line(True)) < 5e-2


# ---------------------------------------------------------------------------
# Effect on the trajectory
@pytest.fixture(scope="module")
def full_model_position():
    return _position_after_one_day()


@pytest.mark.parametrize("switched_off, low_m, high_m", [
    # Orders of magnitude after one day at 500 km for a 100 kg, 0.5 m^2 satellite.
    ({"gravity_field_degree": None}, 200.0, 10_000.0),   # 20x20 field instead of J2 only
    ({"third_body": False}, 10.0, 1_000.0),              # Sun and Moon
    ({"srp_properties": None}, 0.05, 20.0),              # solar radiation pressure
])
def test_each_perturbation_moves_the_satellite_by_a_plausible_amount(
    full_model_position, switched_off, low_m, high_m
):
    difference_m = _position_after_one_day(**switched_off).subtract(full_model_position).getNorm()
    assert low_m < difference_m < high_m


def test_srp_effect_grows_with_the_area():
    baseline = _position_after_one_day(srp_properties=None)
    small = _position_after_one_day(srp_properties=SolarRadiationProperties(0.5, 1.5))
    large = _position_after_one_day(srp_properties=SolarRadiationProperties(1.0, 1.5))
    assert large.subtract(baseline).getNorm() == pytest.approx(
        2 * small.subtract(baseline).getNorm(), rel=0.2
    )


# ---------------------------------------------------------------------------
# Satellite values and engine plumbing
def test_srp_properties_are_validated():
    with pytest.raises(ValueError):
        SolarRadiationProperties(cross_section_m2=0.0)
    with pytest.raises(ValueError):
        SolarRadiationProperties(reflectivity_coefficient=0.9)
    with pytest.raises(ValueError):
        SolarRadiationProperties(reflectivity_coefficient=2.1)
    assert SolarRadiationProperties(1.0, 2.0).reflectivity_coefficient == 2.0


def test_engine_uses_the_srp_values_of_the_satellite(monkeypatch):
    from core.models.assets import GroundStationInformation, TimeInterval
    from core.orbit_engine import orekit_engine

    used = []
    real_builder = orekit_engine.build_satellite_propagator

    def spy(satellite_info, srp_properties, **other_forces):
        used.append(srp_properties)
        return real_builder(satellite_info=satellite_info, srp_properties=srp_properties, **other_forces)

    monkeypatch.setattr(orekit_engine, "build_satellite_propagator", spy)
    own, other = _satellite(), _satellite()
    own.name, own.srp = "Own", SolarRadiationProperties(1.2, 1.1)
    station = [GroundStationInformation("GS", 78.23, 15.39, 5.0)]
    window = TimeInterval(EPOCH, EPOCH + timedelta(minutes=10))

    orekit_engine.run_orekit_engine("a", [own, other], station, window)
    orekit_engine.run_orekit_engine("b", [own], station, window, default_srp_properties=None)
    assert used == [own.srp, DEFAULT_SRP_PROPERTIES, None]
