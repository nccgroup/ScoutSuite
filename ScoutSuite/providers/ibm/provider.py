import os

from ScoutSuite.providers.base.provider import BaseProvider
from ScoutSuite.providers.ibm.services import IBMServicesConfig


class IBMProvider(BaseProvider):
    """
    Implements provider for IBM Cloud
    """

    def __init__(self,
                 report_dir=None, timestamp=None, services=None, skipped_services=None, **kwargs):

        services = [] if services is None else services
        skipped_services = [] if skipped_services is None else skipped_services

        self.metadata_path = '%s/metadata.json' % os.path.split(os.path.abspath(__file__))[0]

        self.provider_code = 'ibm'
        self.provider_name = 'IBM Cloud'
        self.environment = 'default'

        self.services_config = IBMServicesConfig

        self.credentials = kwargs['credentials']
        self.account_id = self.credentials.account_id

        super().__init__(report_dir, timestamp, services, skipped_services)

    def get_report_name(self):
        """
        Returns the name of the report using the provider's configuration
        """
        if self.account_id:
            return f'ibm-{self.account_id}'
        else:
            return 'ibm'
