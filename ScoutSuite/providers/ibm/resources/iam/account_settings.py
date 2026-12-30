import asyncio

from ScoutSuite.providers.ibm.resources.base import IBMResources


class AccountSettings(IBMResources):
    """
    The IAM settings of the account. This is one object, not a collection of resources: the settings are the items of
    the resource. A setting that could not be read is missing.
    """

    async def fetch_all(self, **kwargs):
        identity, access_groups = await asyncio.gather(self.facade.iam.get_identity_account_settings(),
                                                       self.facade.iam.get_access_groups_account_settings())
        if identity:
            for setting in ('mfa', 'restrict_create_platform_apikey', 'restrict_create_service_id',
                            'session_expiration_in_seconds', 'session_invalidation_in_seconds',
                            'max_sessions_per_identity', 'allowed_ip_addresses', 'restrict_user_list_visibility'):
                self[setting] = identity.get(setting)
        if access_groups:
            self['public_access_enabled'] = access_groups.get('public_access_enabled')
