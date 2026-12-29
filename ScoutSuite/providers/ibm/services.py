from ScoutSuite.providers.base.services import BaseServicesConfig
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials


class IBMServicesConfig(BaseServicesConfig):
    """
    Each IBM Cloud service is an attribute of this class. The services are added by the service-specific
    sub-tasks of the provider.
    """

    def __init__(self, credentials: IBMCredentials = None, **kwargs):
        super().__init__(credentials)

    def _is_provider(self, provider_name):
        return provider_name == 'ibm'
