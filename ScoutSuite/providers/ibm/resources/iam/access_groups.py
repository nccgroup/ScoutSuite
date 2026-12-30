from ScoutSuite.providers.ibm.facade.iam import PUBLIC_ACCESS_GROUP_ID
from ScoutSuite.providers.ibm.resources.base import IBMResources
from ScoutSuite.providers.utils import get_and_set_concurrently


class AccessGroups(IBMResources):
    """
    The access groups of the account and their members.
    """

    async def fetch_all(self, **kwargs):
        for raw_group in await self.facade.iam.get_access_groups():
            group = self._parse_group(raw_group)
            if group:
                self[group['id']] = group
        # The members of the Public Access group are everybody, they cannot be listed
        groups_with_members = [group for group in self.values() if not group['is_public']]
        await get_and_set_concurrently([self._get_and_set_members], groups_with_members)

    @staticmethod
    def _parse_group(raw_group):
        group_id = raw_group.get('id')
        if not group_id:
            return None
        return {
            'id': group_id,
            'name': raw_group.get('name') or group_id,
            'description': raw_group.get('description'),
            'is_public': group_id == PUBLIC_ACCESS_GROUP_ID,
            'members': [],
            'members_count': 0
        }

    async def _get_and_set_members(self, group, **kwargs):
        members = []
        for raw_member in await self.facade.iam.get_access_group_members(group['id']):
            if raw_member.get('iam_id'):
                members.append({'iam_id': raw_member['iam_id'], 'type': raw_member.get('type'),
                                'name': raw_member.get('name')})
        group['members'] = members
        group['members_count'] = len(members)
