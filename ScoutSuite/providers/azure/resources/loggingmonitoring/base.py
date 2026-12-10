from ScoutSuite.providers.azure.resources.subscriptions import Subscriptions

from .log_profiles import LogProfiles
from .diagnostic_settings import DiagnosticSettings
from .activity_log_alerts import ActivityLogAlerts
from .resources import Resources
from .log_analytics_workspaces import LogAnalyticsWorkspaces


class LoggingMonitoring(Subscriptions):
    _children = [
        (LogProfiles, 'log_profiles'),
        (DiagnosticSettings, 'diagnostic_settings'),
        (ActivityLogAlerts, 'log_alerts'),
        (Resources, 'resources_logging'),
        (LogAnalyticsWorkspaces, 'log_analytics_workspaces'),
    ]
