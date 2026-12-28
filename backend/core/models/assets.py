# core/models/assets.py
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

APPROXIMATE_ECI_FRAME = "ECI (GMST-only GCRF approximation)"


@dataclass(frozen=True)
class DragProperties:
    """Satellite properties needed for atmospheric drag.

    They come from the SatOS satellite variables mass, cross_section and drag_coefficient.
    The defaults below are the fallback for satellites without these variables. They are
    ASSUMPTIONS for a small VLEO satellite (drag coefficient * area / mass = 0.011 m^2/kg).
    """
    mass_kg: float = 100.0
    cross_section_m2: float = 0.5
    drag_coefficient: float = 2.2

    def __post_init__(self) -> None:
        from math import isfinite
        values = (self.mass_kg, self.cross_section_m2, self.drag_coefficient)
        if not all(isfinite(value) and value > 0.0 for value in values):
            raise ValueError("Drag properties must be finite and greater than zero.")


DEFAULT_DRAG_PROPERTIES = DragProperties()


@dataclass(frozen=True)
class SolarRadiationProperties:
    """Satellite properties needed for solar radiation pressure (cannonball model).

    They come from the SatOS satellite variables srp_cross_section and
    reflectivity_coefficient. The sun-facing area is separate from the drag cross section,
    because solar panels usually add much more area towards the Sun than in flight
    direction. The mass is shared with the drag properties.
    The defaults below are the fallback for satellites without these variables. They are
    ASSUMPTIONS for a small satellite: the drag cross section and Cr = 1.5, between a
    perfect absorber (1.0) and a perfect mirror (2.0).
    """
    cross_section_m2: float = 0.5
    reflectivity_coefficient: float = 1.5

    def __post_init__(self) -> None:
        from math import isfinite
        if not (isfinite(self.cross_section_m2) and self.cross_section_m2 > 0.0):
            raise ValueError("The SRP cross section must be finite and greater than zero.")
        if not (isfinite(self.reflectivity_coefficient) and 1.0 <= self.reflectivity_coefficient <= 2.0):
            raise ValueError("The reflectivity coefficient must lie between 1.0 and 2.0.")


DEFAULT_SRP_PROPERTIES = SolarRadiationProperties()


@dataclass
class SatelliteInformation:
    name: str
    position_r: List[float]
    velocity_v: List[float]
    state_timestamp: datetime
    # None: SatOS holds no usable drag values, the propagation uses its default.
    drag: Optional[DragProperties] = None
    # None: SatOS holds no usable SRP values, the propagation uses its default.
    srp: Optional[SolarRadiationProperties] = None


@dataclass
class GroundStationInformation:
    name: str
    latitude: float
    longitude: float
    min_link_elevation: float


@dataclass
class TimeInterval:
    start_time: datetime
    end_time: datetime


@dataclass(frozen=True)
class SatelliteStateInputDefinition:
    """User-facing orbital elements for one satellite.

    altitude_m is the semi-major-axis height above Constants.R_E. All angles
    are in degrees, and ascending_node_longitude_deg is east-positive.
    """
    name: str
    altitude_m: float
    eccentricity: float
    inclination_deg: float
    ascending_node_longitude_deg: float
    argument_of_periapsis_deg: float = 0.0
    mean_anomaly_deg: float = 0.0

    def __post_init__(self) -> None:
        from math import isfinite
        if not self.name.strip():
            raise ValueError("Satellite name must not be empty.")

        numeric_values = (
            self.altitude_m,
            self.eccentricity,
            self.inclination_deg,
            self.ascending_node_longitude_deg,
            self.argument_of_periapsis_deg,
            self.mean_anomaly_deg,
        )
        if not all(isfinite(value) for value in numeric_values):
            raise ValueError("Satellite elements must contain only finite values.")

        if self.altitude_m <= 0.0:
            raise ValueError("altitude_m must be greater than zero.")
        if not 0.0 <= self.eccentricity < 1.0:
            raise ValueError("eccentricity must satisfy 0 <= e < 1.")
        if not 0.0 < self.inclination_deg < 180.0:
            raise ValueError(
                "inclination_deg must be between 0 and 180 degrees; "
                "equatorial orbits have no unique ascending node."
            )


@dataclass(frozen=True)
class SatelliteState:
    """Cartesian initial state generated at the shared scenario epoch."""
    name: str
    epoch_utc: datetime
    raan_deg: float
    rv: list[float] | tuple[float, ...]
    reference_frame: str = APPROXIMATE_ECI_FRAME

    def __post_init__(self) -> None:
        import numpy as np
        rv_arr = np.asarray(self.rv, dtype=np.float64).copy()
        if rv_arr.shape != (6,) or not np.all(np.isfinite(rv_arr)):
            raise ValueError("rv must be a finite six-element vector.")
        object.__setattr__(self, "rv", tuple(rv_arr.tolist()))

    @property
    def position_m(self) -> list[float]:
        return list(self.rv[:3])

    @property
    def velocity_m_s(self) -> list[float]:
        return list(self.rv[3:])


@dataclass(frozen=True)
class UpdateSatelliteStateConfig:
    """Shared scenario epoch and satellite definitions."""
    epoch_utc: datetime
    satellites: tuple[SatelliteStateInputDefinition, ...]
