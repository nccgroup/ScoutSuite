import datetime
from azure.mgmt.monitor import MonitorManagementClient
from azure.mgmt.storage import StorageManagementClient

from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.azure.utils import arm_get_paginated
from ScoutSuite.providers.utils import run_concurrently, get_and_set_concurrently
from ScoutSuite.utils import get_user_agent


class StorageAccountsFacade:

    def __init__(self, credentials):
        self.credentials = credentials

    def get_client(self, subscription_id: str):
        client = StorageManagementClient(self.credentials.get_credentials(),
                                         subscription_id=subscription_id,
                                         user_agent=get_user_agent())
        return client

    async def get_storage_accounts(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            storage_accounts = await run_concurrently(
                lambda: list(client.storage_accounts.list())
            )
        except Exception as e:
            print_exception(f'Failed to retrieve storage accounts: {e}')
            return []
        else:
            # Enrich from ARM REST 2023-01-01 for publicNetworkAccess and defaultToOAuthAuthentication
            rest_accounts, err = await arm_get_paginated(
                self.credentials,
                f'/subscriptions/{subscription_id}/providers/Microsoft.Storage/storageAccounts?api-version=2023-01-01',
            )
            if not err and rest_accounts:
                rest_by_id = {(a.get('id') or '').lower(): a for a in rest_accounts}
                for sa in storage_accounts:
                    rest_sa = rest_by_id.get((getattr(sa, 'id', '') or '').lower())
                    if rest_sa:
                        props = rest_sa.get('properties') or {}
                        setattr(sa, 'public_network_access', props.get('publicNetworkAccess'))
                        setattr(sa, 'default_to_o_auth_authentication', props.get('defaultToOAuthAuthentication'))
                        if getattr(sa, 'minimum_tls_version', None) is None:
                            setattr(sa, 'minimum_tls_version', props.get('minimumTlsVersion'))
                        if getattr(sa, 'allow_blob_public_access', None) is None:
                            setattr(sa, 'allow_blob_public_access', props.get('allowBlobPublicAccess'))
            await get_and_set_concurrently([self._get_and_set_activity_logs], storage_accounts,
                                           subscription_id=subscription_id)
            return storage_accounts

    async def get_blob_containers(self, resource_group_name, storage_account_name, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            containers = await run_concurrently(
                lambda: list(client.blob_containers.list(resource_group_name, storage_account_name))
            )

        except Exception as e:
            print_exception(f'Failed to retrieve blob containers: {e}')
            return []
        else:
            return containers

    async def get_blob_services(self, resource_group_name, storage_account_name, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            blob_services = await run_concurrently(
                lambda: list(client.blob_services.list(resource_group_name, storage_account_name))
            )

        except Exception as e:
            print_exception(f'Failed to retrieve blob services: {e}')
            return []
        else:

            return blob_services

    async def _get_and_set_activity_logs(self, storage_account, subscription_id: str):
        client = MonitorManagementClient(self.credentials.get_credentials(), subscription_id, user_agent=get_user_agent())

        # Time format used by Azure API:
        time_format = "%Y-%m-%dT%H:%M:%S.%f"
        # Azure API uses UTC time, we need to use the same to avoid bad requests:
        utc_now = datetime.datetime.utcnow()
        # Activity logs are only archived for a period of 90 days max (requesting a timespan of more than that ends up
        # with a bad request):
        timespan = datetime.timedelta(90)

        logs_filter = " and ".join([
            "eventTimestamp ge {}".format((utc_now - timespan).strftime(time_format)),
            "eventTimestamp le {}".format(utc_now.strftime(time_format)),
            f"resourceId eq {storage_account.id}",
        ])
        try:
            activity_logs = await run_concurrently(
                lambda: list(client.activity_logs.list(filter=logs_filter, select="eventTimestamp, operationName"))
            )
        except Exception as e:
            print_exception(f'Failed to retrieve activity logs: {e}')
            setattr(storage_account, 'activity_logs', [])
        else:
            setattr(storage_account, 'activity_logs', activity_logs)
