from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials


class IBMFacade:
    """
    Entry point to the IBM Cloud APIs. One facade per service is added by the service-specific sub-tasks.
    """

    def __init__(self, credentials: IBMCredentials):
        self._credentials = credentials
