from ScoutSuite.providers.azure.resources.subscriptions import Subscriptions

from .vaults import Vaults
from .managed_hsms import ManagedHsms


class KeyVaults(Subscriptions):
    _children = [
        (Vaults, 'vaults'),
        (ManagedHsms, 'managed_hsms'),
    ]
