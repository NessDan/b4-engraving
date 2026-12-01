"""Exception types shared across the station.

Every error carries a message written for the operator: one plain sentence saying what
went wrong. Log the technical detail separately.
"""

from __future__ import annotations


class StationError(Exception):
    """Base class for every error the station raises on purpose."""


class ConfigError(StationError):
    """The configuration file is missing, malformed, or asks for something unsafe."""


class ArtworkError(StationError):
    """Artwork is outside the engraving profile or cannot be turned into a plan.

    The job is rejected and never engraved.
    """


class PlanError(StationError):
    """A plan would leave the allowed area or exceed a limit (size, time, power)."""


class ControllerError(StationError):
    """The laser controller did not behave as expected."""


class ControllerNotFound(ControllerError):
    """No controller on USB. Normal when the laser is switched off."""


class ControllerTimeout(ControllerError):
    """The controller did not answer, or did not become ready, in time."""


class ControllerProtocolError(ControllerError):
    """The controller answered with something we do not understand."""


class InterlockError(StationError):
    """Something tried to start emission without a valid pedal authorization.

    Seeing this means a bug or an attack, never an operator mistake. It must always be
    logged at the highest level.
    """


class BackendError(StationError):
    """The backend could not be reached or answered badly. The station keeps working
    with the jobs it already has."""


class StoreError(StationError):
    """The local job database is unreadable or inconsistent."""
