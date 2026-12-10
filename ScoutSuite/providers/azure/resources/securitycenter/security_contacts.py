from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.utils import get_non_provider_id


class SecurityContacts(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_contact in await self.facade.securitycenter.get_security_contacts(self.subscription_id):
            id, security_contact = self._parse_security_contact(raw_contact)
            self[id] = security_contact

    def _parse_security_contact(self, security_contact):
        security_contact_dict = {}
        if isinstance(security_contact, dict):
            raw_id = (security_contact.get('id') or security_contact.get('name') or '').lower()
            name = security_contact.get('name')
            props = security_contact.get('properties') or {}
            email = props.get('emails') or props.get('email') or ''
            phone = props.get('phone') or ''
            # 2023-12-01-preview schema
            notif_role = props.get('notificationsByRole') or {}
            alerts_to_admins = (
                str(notif_role.get('state', '')).lower() == 'on'
                and 'owner' in [str(r).lower() for r in (notif_role.get('roles') or [])]
            ) if notif_role else (str(props.get('alertsToAdmins', '')).lower() == 'on')

            sources = props.get('notificationsSources') or []
            alert_notif = False
            attack_path_notif = False
            alert_min_sev = None
            attack_path_min_risk = None
            if sources:
                for src in sources:
                    stype = (src.get('sourceType') or '').lower()
                    if stype == 'alert':
                        alert_notif = str(src.get('state', '')).lower() == 'on'
                        alert_min_sev = src.get('minimalSeverity')
                    elif stype == 'attackpath':
                        attack_path_notif = str(src.get('state', '')).lower() == 'on'
                        attack_path_min_risk = src.get('minimalRiskLevel')
            else:
                alert_notif_obj = props.get('alertNotifications')
                if isinstance(alert_notif_obj, dict):
                    alert_notif = str(alert_notif_obj.get('state', '')).lower() == 'on'
                    alert_min_sev = alert_notif_obj.get('minimalSeverity')
                else:
                    alert_notif = str(alert_notif_obj or '').lower() == 'on'
            add_props = {}
        else:
            raw_id = security_contact.id.lower()
            name = security_contact.name
            email = security_contact.email or ''
            phone = security_contact.phone or ''
            alert_notif = security_contact.alert_notifications == "On"
            alerts_to_admins = security_contact.alerts_to_admins == "On"
            attack_path_notif = False
            alert_min_sev = None
            attack_path_min_risk = None
            add_props = security_contact.additional_properties

        security_contact_dict['id'] = get_non_provider_id(raw_id)
        security_contact_dict['name'] = name
        security_contact_dict['email'] = email
        security_contact_dict['has_email'] = bool(str(email).strip())
        security_contact_dict['phone'] = phone
        security_contact_dict['alert_notifications'] = alert_notif
        security_contact_dict['alert_minimal_severity'] = alert_min_sev
        security_contact_dict['alerts_to_admins'] = alerts_to_admins
        security_contact_dict['attack_path_notifications'] = attack_path_notif
        security_contact_dict['attack_path_minimal_risk_level'] = attack_path_min_risk
        security_contact_dict['additional_properties'] = add_props

        return security_contact_dict['id'], security_contact_dict
