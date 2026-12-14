import re

from engine_replicate import metadata


def test_service_regions_shape():
    regions = metadata.SERVICE_REGIONS
    assert isinstance(regions, tuple) and regions
    assert len(set(regions)) == len(regions)
    assert set(regions) <= {"global", "china"}


def test_refused_countries_shape():
    refused = metadata.REFUSED_COUNTRIES
    assert isinstance(refused, tuple)
    assert len(set(refused)) == len(refused)
    assert all(re.fullmatch(r"[A-Z]{2}", c) for c in refused)
