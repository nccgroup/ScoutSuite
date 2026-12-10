from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources


REQUIRED_ACTIVITY_LOG_CATEGORIES = {'administrative', 'alert', 'policy', 'security'}


def _has_destination(setting):
    if isinstance(setting, dict):
        props = setting.get('properties') or setting
        return any(
            bool(props.get(k))
            for k in (
                'workspaceId',
                'storageAccountId',
                'eventHubAuthorizationRuleId',
                'marketplacePartnerId',
                'serviceBusRuleId',
            )
        )
    return any(
        bool(getattr(setting, attr, None))
        for attr in (
            'workspace_id',
            'storage_account_id',
            'event_hub_authorization_rule_id',
            'marketplace_partner_id',
            'service_bus_rule_id',
        )
    )


def _enabled_categories(setting):
    cats = set()
    if isinstance(setting, dict):
        props = setting.get('properties') or setting
        logs = props.get('logs') or []
        for log in logs:
            if log.get('enabled'):
                cat = (log.get('category') or log.get('categoryGroup') or '').lower()
                if cat:
                    cats.add(cat)
    else:
        logs = getattr(setting, 'logs', None) or []
        for log in logs:
            if getattr(log, 'enabled', False):
                cat = (getattr(log, 'category', None) or getattr(log, 'category_group', None) or '').lower()
                if cat:
                    cats.add(cat)
    return cats


class DiagnosticSettings(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        settings = await self.facade.loggingmonitoring.get_subscription_diagnostic_settings(
            self.subscription_id
        )
        diagnostic_dict = {}
        valid_settings = [s for s in (settings or []) if _has_destination(s) and _enabled_categories(s)]
        diagnostic_dict['diagnostic_exist'] = len(valid_settings) > 0
        diagnostic_dict['captures_required_categories'] = any(
            REQUIRED_ACTIVITY_LOG_CATEGORIES.issubset(_enabled_categories(s))
            for s in valid_settings
        )

        # CIS 6.1.3.1: Ensure Application Insights are configured
        app_insights, ai_err = await self.facade.loggingmonitoring.get_app_insights(self.subscription_id)
        if ai_err:
            diagnostic_dict['app_insights_status'] = 'error'
            diagnostic_dict['app_insights_configured'] = None
            diagnostic_dict['app_insights_error'] = ai_err
        else:
            diagnostic_dict['app_insights_status'] = 'ok'
            diagnostic_dict['app_insights_count'] = len(app_insights)
            diagnostic_dict['app_insights_configured'] = len(app_insights) > 0

        self[self.subscription_id] = diagnostic_dict
