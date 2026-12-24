"""fleetkit: run a fleet of Claude Code sessions on one repository."""

__version__ = "0.1.0"


class FleetError(Exception):
    """A refusal or failure with a message meant for the person at the terminal.

    The CLI prints the message to stderr and exits 1. Hook handlers never let
    it escape: the dispatcher logs it and carries on.
    """
