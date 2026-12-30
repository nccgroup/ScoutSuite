from ScoutSuite.providers.base.services import BaseServicesConfig
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.base import IBMFacade
from ScoutSuite.providers.ibm.resources.cos.base import COS
from ScoutSuite.providers.ibm.resources.iam.base import IAM
from ScoutSuite.providers.ibm.resources.vpc.base import VPC


class IBMServicesConfig(BaseServicesConfig):
    """
    Each IBM Cloud service is an attribute of this class. The services are added by the service-specific
    sub-tasks of the provider.
    """

    def __init__(self, credentials: IBMCredentials = None, **kwargs):
        super().__init__(credentials)

        # The facade holds the credentials: it is a local variable, not an attribute of this object, which is saved in
        # the report. The services are dicts, and the report encoder only saves their items, not their attributes.
        facade = IBMFacade(credentials)

        self.iam = IAM(facade)
        self.cos = COS(facade)
        self.vpc = VPC(facade)

    def _is_provider(self, provider_name):
        return provider_name == 'ibm'
