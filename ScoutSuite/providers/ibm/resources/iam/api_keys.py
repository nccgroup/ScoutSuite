import asyncio
import datetime

from dateutil import parser

from ScoutSuite.providers.ibm.resources.base import IBMResources

API_KEY_TYPES = ('user', 'serviceid')


def is_expired(expires_at):
    """
    Whether the date of expiration of an API key has passed. A key that does not expire, or whose date cannot be read,
    is not expired: it is checked like the other keys.
    """
    if not expires_at:
        return False
    try:
        date = parser.parse(expires_at)
    except (ValueError, OverflowError, TypeError):
        return False
    if date.tzinfo is None:
        date = date.replace(tzinfo=datetime.timezone.utc)
    return date <= datetime.datetime.now(datetime.timezone.utc)


class ApiKeys(IBMResources):
    """
    The API keys of the users and of the service IDs of the account.

    Only the fields that are listed in _parse_api_key are kept. The key itself ('apikey', which the API returns in some
    cases) must never reach the report.
    """

    async def fetch_all(self, **kwargs):
        results = await asyncio.gather(*(self.facade.iam.get_api_keys(key_type) for key_type in API_KEY_TYPES))
        for key_type, raw_api_keys in zip(API_KEY_TYPES, results):
            for raw_api_key in raw_api_keys:
                api_key = self._parse_api_key(raw_api_key, key_type)
                if api_key:
                    self[api_key['id']] = api_key

    @staticmethod
    def _parse_api_key(raw_api_key, key_type):
        api_key_id = raw_api_key.get('id')
        if not api_key_id:
            return None
        return {
            'id': api_key_id,
            'name': raw_api_key.get('name') or api_key_id,
            'iam_id': raw_api_key.get('iam_id'),
            'type': key_type,
            'created_at': raw_api_key.get('created_at'),
            'created_by': raw_api_key.get('created_by'),
            'modified_at': raw_api_key.get('modified_at'),
            'locked': raw_api_key.get('locked'),
            'disabled': raw_api_key.get('disabled'),
            'expires_at': raw_api_key.get('expires_at'),
            'expired': is_expired(raw_api_key.get('expires_at')),
            'last_authn': (raw_api_key.get('activity') or {}).get('last_authn')
        }
