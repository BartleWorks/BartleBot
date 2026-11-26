"""The airship flights to and from Digmoore Station.

On every one the skip prompt shows wherever a player stands, so there is nowhere to walk to
clear it. The Ironworks flight also lands in an instance, and players who skip into one all at
once can land in different instances: one has to skip and load in before the rest do
(``nodes/zone_entry/ride_skip.py``). Hyde Park and Chelsea Court are not instanced, so their
flights, both ways, are skipped by everyone at once.
"""

FLIGHTS = frozenset(
    {
        "Marleybone/MB_Station/MB_FlightToCourt",
        "Marleybone/MB_Station/MB_FlightFromCourt",
        "Marleybone/MB_Station/MB_FlightToHydePark",
        "Marleybone/MB_Station/MB_FlightFromHydePark",
        "Marleybone/MB_Station/MB_FlightToIronworks",
    }
)

FLIGHTS_INTO_AN_INSTANCE = frozenset({"Marleybone/MB_Station/MB_FlightToIronworks"})


def is_flight(zone: str) -> bool:
    """True when *zone* names one of the flights. A pattern with wildcards names none."""
    return zone in FLIGHTS


def lands_in_an_instance(zone: str) -> bool:
    """True when *zone* is a flight into an instance, which one player has to skip first."""
    return zone in FLIGHTS_INTO_AN_INSTANCE
