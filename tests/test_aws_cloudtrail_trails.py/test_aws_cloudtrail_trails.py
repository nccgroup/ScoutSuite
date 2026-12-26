from ScoutSuite.providers.aws.resources.cloudtrail.trails import Trails


def make_trails():
    trails = Trails.__new__(Trails)
    trails.region = 'us-east-1'
    return trails


def make_raw_trail(event_selectors=None):
    raw_trail = {
        'Name': 'test-trail',
        'S3BucketName': 'test-bucket',
        'HomeRegion': 'us-east-1',
    }
    if event_selectors is not None:
        raw_trail['EventSelectors'] = event_selectors
    return raw_trail


def parse(event_selectors=None):
    _, trail = make_trails()._parse_trail(make_raw_trail(event_selectors))
    return trail


def selector(data_resources, management):
    return {'DataResources': data_resources, 'IncludeManagementEvents': management}


def test_data_events_first_selector():
    trail = parse([
        selector([{'Type': 'AWS::S3::Object'}], False),
        selector([], True),
    ])
    assert trail['DataEventsEnabled'] is True
    assert trail['ManagementEventsEnabled'] is True


def test_data_events_last_selector():
    trail = parse([
        selector([], False),
        selector([{'Type': 'AWS::S3::Object'}], True),
    ])
    assert trail['DataEventsEnabled'] is True
    assert trail['ManagementEventsEnabled'] is True


def test_no_selector_enables_events():
    trail = parse([{}, selector([], False)])
    assert trail['DataEventsEnabled'] is False
    assert trail['ManagementEventsEnabled'] is False


def test_no_event_selectors():
    trail = parse()
    assert trail['DataEventsEnabled'] is False
    assert trail['ManagementEventsEnabled'] is False
