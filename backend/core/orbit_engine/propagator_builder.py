from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from org.orekit.propagation import BoundedPropagator, SpacecraftState
    from org.orekit.propagation.numerical import NumericalPropagator
    from org.orekit.frames import Frame
    from org.orekit.time import AbsoluteDate
from datetime import datetime
from functools import lru_cache

from core.models.assets import (
    DEFAULT_DRAG_PROPERTIES,
    DragProperties,
    SatelliteInformation,
)
from core.orbit_engine.time_utils import normalize_datetime_to_utc


# ==========================================
# CONSTANTS
DEFAULT_POSITION_TOLERANCE_M = 10.0

# Below this altitude a satellite is treated as re-entered and propagation stops.
REENTRY_ALTITUDE_M = 120_000.0


# ==========================================
# SATELLITE PROPAGATOR SETUP
def build_satellite_propagator(
    satellite_info: SatelliteInformation,
    position_tolerance_m: float = DEFAULT_POSITION_TOLERANCE_M,
    drag_properties: DragProperties | None = DEFAULT_DRAG_PROPERTIES,
) -> tuple[NumericalPropagator, Frame]:
    """Build an Orekit numerical propagator from a Cartesian GCRF satellite state.

    drag_properties=None disables atmospheric drag (central attraction plus J2 only).

    setup_orekit_environment must run before this function imports Orekit classes.
    """
    if position_tolerance_m <= 0.0:
        raise ValueError("The position tolerance must be a positive number.")

    from orekit_jpype.pyhelpers import datetime_to_absolutedate
    from org.hipparchus.geometry.euclidean.threed import Vector3D
    from org.hipparchus.ode.nonstiff import DormandPrince853Integrator
    from org.orekit.forces.gravity import J2OnlyPerturbation, NewtonianAttraction
    from org.orekit.frames import FramesFactory
    from org.orekit.orbits import CartesianOrbit, OrbitType
    from org.orekit.propagation import SpacecraftState
    from org.orekit.propagation.numerical import NumericalPropagator
    from org.orekit.utils import IERSConventions, PVCoordinates

    from core.astrodynamics.constants import Constants

    state_timestamp = normalize_datetime_to_utc(satellite_info.state_timestamp)
    state_absolute_date = datetime_to_absolutedate(state_timestamp)

    inertial_frame = FramesFactory.getGCRF()
    earth_fixed_frame = FramesFactory.getITRF(IERSConventions.IERS_2010, True)

    # The domain model stores the Cartesian state in GCRF meters and meters per second.
    position_vector_m = Vector3D(
        float(satellite_info.position_r[0]),
        float(satellite_info.position_r[1]),
        float(satellite_info.position_r[2]),
    )
    velocity_vector_mps = Vector3D(
        float(satellite_info.velocity_v[0]),
        float(satellite_info.velocity_v[1]),
        float(satellite_info.velocity_v[2]),
    )

    pv_coordinates = PVCoordinates(
        position_vector_m,
        velocity_vector_mps,
    )
    initial_orbit = CartesianOrbit(
        pv_coordinates,
        inertial_frame,
        state_absolute_date,
        Constants.MU_E,
    )
    initial_spacecraft_state = SpacecraftState(initial_orbit)
    if drag_properties is not None:
        initial_spacecraft_state = initial_spacecraft_state.withMass(
            float(drag_properties.mass_kg)
        )

    tolerance_vectors = NumericalPropagator.tolerances(
        float(position_tolerance_m),
        initial_orbit,
        OrbitType.CARTESIAN,
    )

    minimum_integration_step_seconds = 0.001
    maximum_integration_step_seconds = 60.0

    integrator = DormandPrince853Integrator(
        minimum_integration_step_seconds,
        maximum_integration_step_seconds,
        tolerance_vectors[0],
        tolerance_vectors[1],
    )

    propagator = NumericalPropagator(integrator)
    propagator.setOrbitType(OrbitType.CARTESIAN)
    propagator.setMu(Constants.MU_E)
    propagator.setInitialState(initial_spacecraft_state)

    # Force model: central Earth attraction plus J2, and optionally atmospheric drag.
    propagator.addForceModel(NewtonianAttraction(Constants.MU_E))
    propagator.addForceModel(
        J2OnlyPerturbation(
            Constants.MU_E,
            Constants.R_E,
            Constants.J2_E,
            earth_fixed_frame,
        )
    )

    if drag_properties is not None:
        _add_atmospheric_drag(propagator, drag_properties, earth_fixed_frame)

    return propagator, inertial_frame


@lru_cache(maxsize=1)
def _load_space_weather():
    """Load the CSSI space weather file once per process (it takes a second or two)."""
    from org.orekit.models.earth.atmosphere.data import CssiSpaceWeatherData

    return CssiSpaceWeatherData(CssiSpaceWeatherData.DEFAULT_SUPPORTED_NAMES)


def _add_atmospheric_drag(
    propagator: NumericalPropagator,
    drag_properties: DragProperties,
    earth_fixed_frame: Frame,
) -> None:
    """Add NRLMSISE-00 drag driven by the CSSI space weather file in orekit-data.

    The atmosphere co-rotates with the Earth: Orekit evaluates the drag force with the
    satellite velocity relative to the Earth-fixed air mass.
    """
    from org.orekit.bodies import CelestialBodyFactory, OneAxisEllipsoid
    from org.orekit.forces.drag import DragForce, IsotropicDrag
    from org.orekit.models.earth.atmosphere import NRLMSISE00
    from org.orekit.propagation.events import AltitudeDetector

    from core.astrodynamics.constants import Constants

    earth_shape = OneAxisEllipsoid(Constants.R_E, Constants.f_E, earth_fixed_frame)
    atmosphere = NRLMSISE00(_load_space_weather(), CelestialBodyFactory.getSun(), earth_shape)

    propagator.addForceModel(
        DragForce(
            atmosphere,
            IsotropicDrag(
                float(drag_properties.cross_section_m2),
                float(drag_properties.drag_coefficient),
            ),
        )
    )
    # The default handler stops the propagation when the altitude is crossed downwards.
    propagator.addEventDetector(AltitudeDetector(REENTRY_ALTITUDE_M, earth_shape))


# ==========================================
# SATELLITE PROPAGATION
def _raise_if_reentered(final_state: SpacecraftState, target_date: AbsoluteDate) -> None:
    """The re-entry detector stops the propagation early; turn that into a clear error."""
    if final_state.getDate().durationFrom(target_date) < -1.0:
        raise ValueError(
            f"Satellite re-enters the atmosphere (below {REENTRY_ALTITUDE_M / 1000.0:.0f} km) "
            f"around {final_state.getDate()}, before the end of the planning window. "
            "The satellite state is probably too old for this window; update it first."
        )


def _propagate_to_window_start(
    propagator: NumericalPropagator,
    start_absolute_date: AbsoluteDate,
) -> None:
    """Move the propagator to the window start while watching for re-entry.

    Orekit ignores all event detectors between the satellite state and the window start.
    A satellite that re-enters in that phase would never stop, so with drag enabled this
    leg runs separately with only the re-entry detector attached.
    """
    from org.orekit.propagation.events import AltitudeDetector

    detectors = list(propagator.getEventDetectors())
    reentry_detectors = [d for d in detectors if isinstance(d, AltitudeDetector)]
    if not reentry_detectors:
        return

    propagator.clearEventsDetectors()
    for detector in reentry_detectors:
        propagator.addEventDetector(detector)

    state_at_start = propagator.propagate(start_absolute_date)
    _raise_if_reentered(state_at_start, start_absolute_date)

    propagator.clearEventsDetectors()
    for detector in detectors:
        propagator.addEventDetector(detector)


def propagate_satellite(
    propagator: NumericalPropagator,
    start_time: datetime,
    end_time: datetime,
) -> BoundedPropagator:
    """Propagate one satellite and return the generated Orekit ephemeris.

    setup_orekit_environment must run before this function imports Orekit helpers.
    """
    propagation_start_time = normalize_datetime_to_utc(start_time)
    propagation_end_time = normalize_datetime_to_utc(end_time)

    if propagation_end_time <= propagation_start_time:
        raise ValueError("The propagation end time must be after the start time.")

    from orekit_jpype.pyhelpers import datetime_to_absolutedate

    start_absolute_date = datetime_to_absolutedate(propagation_start_time)
    end_absolute_date = datetime_to_absolutedate(propagation_end_time)

    _propagate_to_window_start(propagator, start_absolute_date)

    # The ephemeris generator records the propagation result for later sampling.
    ephemeris_generator = propagator.getEphemerisGenerator()
    final_state = propagator.propagate(start_absolute_date, end_absolute_date)

    _raise_if_reentered(final_state, end_absolute_date)

    return ephemeris_generator.getGeneratedEphemeris()
