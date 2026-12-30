from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.cos import COSFacade
from ScoutSuite.providers.ibm.facade.iam import IAMFacade
from ScoutSuite.providers.ibm.facade.vpc import VPCFacade


class IBMFacade:
    """
    Entry point to the IBM Cloud APIs. One facade per service. The IBM Cloud SDK is only imported when a facade makes
    its first call, not when it is created.

    The facade holds the credentials, so it must never be an attribute of the services configuration, which is saved
    in the report: see IBMServicesConfig.
    """

    def __init__(self, credentials: IBMCredentials):
        self._credentials = credentials
        self.iam = IAMFacade(credentials)
        self.cos = COSFacade(credentials)
        self.vpc = VPCFacade(credentials)
