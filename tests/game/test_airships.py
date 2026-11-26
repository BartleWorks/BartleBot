"""The airship flights to and from Digmoore Station, against what else names them."""

from bartlebot.game import airships, zone_nav

_DIGMOORE = "Marleybone/MB_Station/MB_Station_Hub"


def test_every_mapped_ride_to_or_from_digmoore_station_is_a_listed_flight():
    """Enter Zone via Object walks nobody on a flight only if its zone is listed."""
    ride_zones = {
        step.params["ride_zone"]
        for step in zone_nav.load().links
        if step.kind == zone_nav.RIDE and _DIGMOORE in (step.from_zone, step.to_zone)
    }

    assert len(ride_zones) == 4
    assert ride_zones <= airships.FLIGHTS


def test_only_the_ironworks_flight_lands_in_an_instance():
    assert airships.FLIGHTS_INTO_AN_INSTANCE == {"Marleybone/MB_Station/MB_FlightToIronworks"}
    assert airships.FLIGHTS_INTO_AN_INSTANCE <= airships.FLIGHTS


def test_a_pattern_names_no_flight():
    assert not airships.is_flight("Marleybone/*")
    assert not airships.lands_in_an_instance("Marleybone/*")
