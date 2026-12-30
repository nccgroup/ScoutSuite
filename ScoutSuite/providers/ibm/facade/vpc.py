from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.common import (IBMIncompleteListError, IBMServiceFacade, IBMUnexpectedResponseError,
                                                    PAGE_SIZE, REQUEST_TIMEOUT_SECONDS, get_query_param)

# The version of the VPC API that Scout is written for. It is set explicitly, so that a new version of the SDK, whose
# default may be a later one, does not change what the API returns. The SDK documents that the behavior of the API is the
# same for any date between 2026-09-01 and 2026-10-07.
API_VERSION = '2026-10-06'


class VPCFacade(IBMServiceFacade):
    """
    Reads the IBM Cloud VPC infrastructure. The VPC API is regional: there is one endpoint, and so one SDK client, for
    each region. Every call is made for a region, and what fails is remembered by region and collection, so that a
    region that fails does not stop the others.

    The lists only have what the identity that runs Scout can view. See doc/ibm-cloud.md.
    """

    service_label = 'VPC'

    def __init__(self, credentials: IBMCredentials, clients=None):
        super().__init__()
        # The SDK clients hold the authenticator, hence the credentials: they are only kept in this object, which must
        # never be an attribute of something that is saved in the report (see IBMServicesConfig).
        self._credentials = credentials
        self._clients = {} if clients is None else clients

    @staticmethod
    def _regional_endpoints():
        # The SDK requires Python >= 3.11 and is only imported when it is used
        from ibm_vpc import VpcV1
        return VpcV1.REGIONAL_ENDPOINTS

    def get_regions(self):
        """
        The names of the regions that the SDK knows. The endpoints are the ones of the SDK, not the ones that the API
        returns: the credentials are not sent to an address that comes from an answer.
        """
        return sorted(self._regional_endpoints())

    def _client(self, region):
        if region not in self._clients:
            from ibm_vpc import VpcV1
            client = VpcV1(version=API_VERSION, authenticator=self._credentials.authenticator)
            client.set_service_url(self._regional_endpoints()[region])
            client.set_http_config({'timeout': REQUEST_TIMEOUT_SECONDS})
            client.enable_retries()
            self._clients[region] = client
        return self._clients[region]

    async def _list_regional(self, region, collection, method, items_key):
        """
        Follows all the pages of a list of a region. Its failure is remembered as '<region>_<collection>'.

        The pages are not a snapshot: if the list changes while it is read, or if the API does not keep one order (it
        does not, for the public gateways), an item can be on two pages, or on none. The number of different items is
        compared with the total that the API gives: if there are fewer, the list is incomplete. This is the same
        failure as a page that cannot be read, and the items that were read are kept (without the repeated ones).
        """
        key = f'{region}_{collection}'
        try:
            client = self._client(region)
        except Exception as e:
            error = e
        else:
            total_counts = []

            def next_token(page):
                total_counts[:] = [page.get('total_count')]
                return get_query_param((page.get('next') or {}).get('href'), 'start')

            items = await self._list_all(
                key, lambda token: getattr(client, method)(start=token, limit=PAGE_SIZE).get_result(), items_key,
                next_token)
            items = self._without_repeated_items(items)
            if key not in self.errors:
                self._check_total_count(key, items, total_counts)
            return items
        self._record_error(key, error)
        return []

    @staticmethod
    def _without_repeated_items(items):
        seen = set()
        unique = []
        for item in items:
            item_id = item.get('id') if isinstance(item, dict) else None
            if item_id is None or item_id not in seen:
                unique.append(item)
            seen.add(item_id)
        return unique

    def _check_total_count(self, key, items, total_counts):
        total = total_counts[0] if total_counts else None
        # The total is a required property of all the lists
        if isinstance(total, bool) or not isinstance(total, int):
            error = IBMUnexpectedResponseError()
        elif len({item['id'] for item in items if isinstance(item, dict) and item.get('id')}) < total:
            error = IBMIncompleteListError()
        else:
            return
        self._record_error(key, error, partial=True)

    async def get_api_regions(self):
        """
        The names of the regions that the API lists, None if they could not be read (recorded as 'regions_list'). The
        API says what the regions of the account are: the SDK only knows the endpoints that it was released with, and
        some of them are not usable. The request is sent to an endpoint of the SDK, not to the one of an answer.
        """
        endpoints = self._regional_endpoints()
        region = 'us-south' if 'us-south' in endpoints else min(endpoints)
        try:
            client = self._client(region)
        except Exception as e:
            error = e
        else:
            result = await self._get_result('regions_list', lambda: client.list_regions(), ['regions'])
            if result is None:
                return None
            regions = result['regions'] if isinstance(result['regions'], list) else []
            names = [item['name'] for item in regions if isinstance(item, dict) and item.get('name')]
            if not names:
                # An account always has regions
                self.record_unexpected_response('regions_list')
                return None
            return names
        self._record_error('regions_list', error)
        return None

    async def get_vpcs(self, region):
        return await self._list_regional(region, 'vpcs', 'list_vpcs', 'vpcs')

    async def get_subnets(self, region):
        return await self._list_regional(region, 'subnets', 'list_subnets', 'subnets')

    async def get_security_groups(self, region):
        """
        The security groups, with their rules.
        """
        return await self._list_regional(region, 'security_groups', 'list_security_groups', 'security_groups')

    async def get_network_acls(self, region):
        """
        The network ACLs, with their rules in the order in which they are evaluated.
        """
        return await self._list_regional(region, 'network_acls', 'list_network_acls', 'network_acls')

    async def get_instances(self, region):
        return await self._list_regional(region, 'instances', 'list_instances', 'instances')

    async def get_floating_ips(self, region):
        return await self._list_regional(region, 'floating_ips', 'list_floating_ips', 'floating_ips')

    async def get_public_gateways(self, region):
        return await self._list_regional(region, 'public_gateways', 'list_public_gateways', 'public_gateways')
