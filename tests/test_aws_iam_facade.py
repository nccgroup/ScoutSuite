import asyncio
from unittest import mock

from ScoutSuite.providers.aws.facade.iam import IAMFacade


async def _run_sync(func):
    return func()


def test_get_policies_filters_permissions_policies():
    session = mock.MagicMock()
    facade = IAMFacade(session)
    sample_policy = {
        'Arn': 'arn:aws:iam::123456789012:policy/AppPolicy',
        'DefaultVersionId': 'v1',
        'PolicyName': 'AppPolicy',
    }

    with mock.patch(
        'ScoutSuite.providers.aws.facade.iam.AWSFacadeUtils.get_all_pages',
        new=mock.AsyncMock(return_value=[sample_policy]),
    ) as mock_get_all_pages, mock.patch.object(
        facade, '_get_and_set_policy_details', new=mock.AsyncMock()
    ) as mock_details:
        policies = asyncio.run(facade.get_policies())

    assert policies == [sample_policy]
    mock_get_all_pages.assert_awaited_once_with(
        'iam',
        None,
        session,
        'list_policies',
        'Policies',
        OnlyAttached=True,
        PolicyUsageFilter='PermissionsPolicy',
    )
    mock_details.assert_awaited_once_with(sample_policy)


def test_get_and_set_policy_details_filters_permissions_policy_entities():
    session = mock.MagicMock()
    facade = IAMFacade(session)
    policy_doc = {
        'Version': '2012-10-17',
        'Statement': [{'Effect': 'Allow', 'Action': 'sts:AssumeRole', 'Resource': '*'}],
    }
    client = mock.MagicMock()
    client.get_policy_version.return_value = {'PolicyVersion': {'Document': policy_doc}}

    policy = {
        'Arn': 'arn:aws:iam::123456789012:policy/SharedPolicy',
        'DefaultVersionId': 'v1',
        'PolicyName': 'SharedPolicy',
    }
    entities_response = {
        'PolicyGroups': [],
        'PolicyRoles': [{'RoleName': 'AppRole', 'RoleId': 'AROA1234567890EXAMPLE'}],
        'PolicyUsers': [{'UserName': 'AppUser', 'UserId': 'AIDA1234567890EXAMPLE'}],
    }

    with mock.patch(
        'ScoutSuite.providers.aws.facade.iam.AWSFacadeUtils.get_client',
        return_value=client,
    ), mock.patch(
        'ScoutSuite.providers.aws.facade.iam.run_concurrently',
        new=_run_sync,
    ), mock.patch(
        'ScoutSuite.providers.aws.facade.iam.AWSFacadeUtils.get_multiple_entities_from_all_pages',
        new=mock.AsyncMock(return_value=entities_response),
    ) as mock_get_entities:
        asyncio.run(facade._get_and_set_policy_details(policy))

    mock_get_entities.assert_awaited_once_with(
        'iam',
        None,
        session,
        'list_entities_for_policy',
        ['PolicyGroups', 'PolicyRoles', 'PolicyUsers'],
        PolicyArn='arn:aws:iam::123456789012:policy/SharedPolicy',
        PolicyUsageFilter='PermissionsPolicy',
    )
    assert policy['PolicyDocument'] == policy_doc
    assert policy['attached_to'] == {
        'roles': [{'name': 'AppRole', 'id': 'AROA1234567890EXAMPLE'}],
        'users': [{'name': 'AppUser', 'id': 'AIDA1234567890EXAMPLE'}],
    }
