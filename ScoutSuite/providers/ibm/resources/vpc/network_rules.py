"""
The network rules of the security groups and of the network ACLs of a VPC: what they allow from the Internet.

A security group only has allow rules, which are all evaluated. A network ACL has allow and deny rules, which are
evaluated in order, the first one that matches decides: an allow rule that earlier rules always match first never
allows anything, and is not an exposure.
"""

import ipaddress
import re

FULL_PORT_RANGE = (1, 65535)

# The ports that are not to be open to the Internet. A rule that opens all the ports is reported on its own.
SENSITIVE_PORTS = {
    22: 'SSH',
    23: 'Telnet',
    445: 'SMB',
    1433: 'SQL Server',
    1521: 'Oracle',
    3306: 'MySQL',
    3389: 'RDP',
    5432: 'PostgreSQL',
    5900: 'VNC',
    6379: 'Redis',
    9200: 'Elasticsearch',
    11211: 'Memcached',
    27017: 'MongoDB',
}

DIRECTIONS = ('inbound', 'outbound')

# The protocols of the rules: the values of the VPC API, as the SDK lists them. The API says that they may expand. A value
# that is not one of them is a rule that Scout does not understand, and not a rule to ignore. The protocols after the
# first five are individual protocols, by name or by number (`number_N`, for the numbers that have no name and are not
# ICMP, TCP or UDP).
EVALUATED_PROTOCOLS = ('any', 'icmp', 'icmp_tcp_udp', 'tcp', 'udp')
NAMED_PROTOCOLS = ('ah', 'esp', 'gre', 'ip_in_ip', 'l2tp', 'rsvp', 'sctp', 'vrrp')
NUMBERS_WITH_A_NAME = (1, 4, 6, 17, 46, 47, 50, 51, 112, 115, 132)
PROTOCOL_NUMBER = re.compile(r'number_(0|[1-9][0-9]{0,2})')


def is_known_protocol(protocol):
    """
    Whether a protocol is one of the values that the API documents.
    """
    if protocol in EVALUATED_PROTOCOLS or protocol in NAMED_PROTOCOLS:
        return True
    match = PROTOCOL_NUMBER.fullmatch(protocol) if isinstance(protocol, str) else None
    return match is not None and int(match.group(1)) <= 255 and int(match.group(1)) not in NUMBERS_WITH_A_NAME


def get_network(value):
    """
    The network of an IP address or a CIDR block, None if it is not one.
    """
    try:
        return ipaddress.ip_network(value, strict=False)
    except (ValueError, TypeError):
        return None


def is_open_to_internet(value):
    """
    Whether an IP address or a CIDR block is every address: 0.0.0.0/0 (or ::/0, which the API may use in the future).
    A smaller range, even a large one, and an address, are not.
    """
    network = get_network(value)
    return network is not None and network.prefixlen == 0


def get_traffic(protocol, port_min=None, port_max=None):
    """
    The traffic that a rule matches, as a list of (kind, first port, last port). The kinds are 'tcp', 'udp', 'icmp' and
    'other' (all the other protocols, which only a rule for all the protocols matches), and the last three have no ports
    (0, 0). A rule for one of the other protocols alone has no traffic that Scout evaluates.
    """
    if protocol == 'any':
        return [('tcp', *FULL_PORT_RANGE), ('udp', *FULL_PORT_RANGE), ('icmp', 0, 0), ('other', 0, 0)]
    if protocol == 'icmp_tcp_udp':
        return [('tcp', *FULL_PORT_RANGE), ('udp', *FULL_PORT_RANGE), ('icmp', 0, 0)]
    if protocol in ('tcp', 'udp'):
        return [(protocol, FULL_PORT_RANGE[0] if port_min is None else port_min,
                 FULL_PORT_RANGE[1] if port_max is None else port_max)]
    if protocol == 'icmp':
        return [('icmp', 0, 0)]
    return []


def format_ports(protocol, port_min, port_max, icmp_type=None, icmp_code=None):
    """
    The ports of a rule, as shown in the report.
    """
    if protocol in ('tcp', 'udp'):
        low = FULL_PORT_RANGE[0] if port_min is None else port_min
        high = FULL_PORT_RANGE[1] if port_max is None else port_max
        if (low, high) == FULL_PORT_RANGE:
            return 'all'
        return str(low) if low == high else f'{low}-{high}'
    if protocol == 'icmp':
        if icmp_type is None:
            return 'all types'
        return f'type {icmp_type}' + ('' if icmp_code is None else f', code {icmp_code}')
    return 'all'


def new_exposure():
    return {'inbound_from_internet': False, 'all': False, 'sensitive': False, 'sensitive_ports': [], 'rules': []}


def add_exposure(exposure, rule_id, traffic):
    """
    Adds what an inbound rule that allows everybody lets in.
    """
    exposure['inbound_from_internet'] = True
    exposure['rules'].append(rule_id)
    for kind, first, last in traffic:
        # Only the ports of TCP and UDP are evaluated. The other protocols (ICMP, and what has no ports) are not a port
        # that is open, even if all of them are: the rule is an inbound rule from the Internet, and nothing more.
        if kind in ('tcp', 'udp'):
            if (first, last) == FULL_PORT_RANGE:
                exposure['all'] = True
            exposure['sensitive_ports'] += [f'{kind}/{port} ({name})' for port, name in SENSITIVE_PORTS.items()
                                            if first <= port <= last]


def finalize_exposure(exposure):
    # The sensitive ports are not reported when all the ports are open: this is reported on its own
    exposure['sensitive_ports'] = sorted(set(exposure['sensitive_ports']))
    exposure['sensitive'] = bool(exposure['sensitive_ports']) and not exposure['all']
    if exposure['all']:
        exposure['sensitive_ports'] = []
    return exposure


# Security groups


def _is_rule(raw_rule):
    return isinstance(raw_rule, dict) and bool(raw_rule.get('id')) and is_known_protocol(raw_rule.get('protocol')) \
        and raw_rule.get('direction') in DIRECTIONS


def parse_security_group_rule(raw_rule):
    """
    A rule of a security group, None if it cannot be understood: it must not be ignored without anybody knowing.
    """
    if not _is_rule(raw_rule):
        return None
    remote = raw_rule.get('remote')
    if not isinstance(remote, dict):
        return None
    if remote.get('cidr_block'):
        remote_type, remote_value = 'cidr', remote['cidr_block']
    elif remote.get('address'):
        remote_type, remote_value = 'ip', remote['address']
    elif remote.get('id') or remote.get('crn'):
        remote_type, remote_value = 'security_group', remote.get('name') or remote.get('id') or remote.get('crn')
    else:
        return None
    local = raw_rule.get('local')
    protocol = raw_rule['protocol']
    return {
        'id': raw_rule['id'],
        'name': raw_rule.get('name') or raw_rule['id'],
        'direction': raw_rule['direction'],
        'protocol': protocol,
        'port_min': raw_rule.get('port_min'),
        'port_max': raw_rule.get('port_max'),
        'ports': format_ports(protocol, raw_rule.get('port_min'), raw_rule.get('port_max'), raw_rule.get('type'),
                              raw_rule.get('code')),
        'remote_type': remote_type,
        'remote': remote_value,
        'remote_security_group_id': remote.get('id') if remote_type == 'security_group' else None,
        'local': (local or {}).get('cidr_block') or (local or {}).get('address'),
        # A rule whose remote is a security group, or one address, is not open to the Internet
        'open_to_internet': remote_type == 'cidr' and is_open_to_internet(remote_value),
    }


def get_security_group_exposure(rules):
    """
    What the rules of a security group let in from the Internet. The security groups are stateful, and have no deny
    rules: the order of the rules does not matter.
    """
    exposure = new_exposure()
    for rule in rules:
        if rule['direction'] == 'inbound' and rule['open_to_internet']:
            add_exposure(exposure, rule['id'], get_traffic(rule['protocol'], rule['port_min'], rule['port_max']))
    return finalize_exposure(exposure)


# Network ACLs


def parse_acl_rule(raw_rule):
    """
    A rule of a network ACL, None if it cannot be understood.
    """
    if not _is_rule(raw_rule) or raw_rule.get('action') not in ('allow', 'deny'):
        return None
    source = get_network(raw_rule.get('source'))
    destination = get_network(raw_rule.get('destination'))
    if source is None or destination is None:
        return None
    protocol = raw_rule['protocol']
    return {
        'id': raw_rule['id'],
        'name': raw_rule.get('name') or raw_rule['id'],
        'action': raw_rule['action'],
        'direction': raw_rule['direction'],
        'protocol': protocol,
        'source': raw_rule['source'],
        'destination': raw_rule['destination'],
        'source_port_min': raw_rule.get('source_port_min'),
        'source_port_max': raw_rule.get('source_port_max'),
        'destination_port_min': raw_rule.get('destination_port_min'),
        'destination_port_max': raw_rule.get('destination_port_max'),
        'icmp_type': raw_rule.get('type'),
        'icmp_code': raw_rule.get('code'),
        'ports': format_ports(protocol, raw_rule.get('destination_port_min'), raw_rule.get('destination_port_max'),
                              raw_rule.get('type'), raw_rule.get('code')),
        # 'allowed' if the rule lets in traffic from the Internet, 'never_matches' if it would, but the rules before it
        # match first. None for the other rules.
        'internet_ingress': None,
    }


def order_acl_rules(raw_rules):
    """
    The rules of a network ACL in the order in which they are evaluated. Each rule says which rule is immediately after
    it ('before'), and the last one has none. None if the rules do not make one chain: the order is not known.
    """
    if not raw_rules:
        return []
    by_id = {raw_rule.get('id'): raw_rule for raw_rule in raw_rules if isinstance(raw_rule, dict)}
    if None in by_id or len(by_id) != len(raw_rules):
        return None
    next_ids = {rule_id: (raw_rule.get('before') or {}).get('id') for rule_id, raw_rule in by_id.items()}
    after_another = set(next_ids.values())
    firsts = [rule_id for rule_id in by_id if rule_id not in after_another]
    if len(firsts) != 1:
        return None
    ordered = []
    rule_id = firsts[0]
    while rule_id:
        if rule_id not in by_id or by_id[rule_id] in ordered:
            return None
        ordered.append(by_id[rule_id])
        rule_id = next_ids[rule_id]
    return ordered if len(ordered) == len(raw_rules) else None


def _span(rule, kind):
    if kind in ('tcp', 'udp') and rule['protocol'] in ('tcp', 'udp'):
        return (FULL_PORT_RANGE[0] if rule['destination_port_min'] is None else rule['destination_port_min'],
                FULL_PORT_RANGE[1] if rule['destination_port_max'] is None else rule['destination_port_max'])
    return FULL_PORT_RANGE if kind in ('tcp', 'udp') else (0, 0)


def _matches_whole(earlier, rule, kind):
    """
    Whether the earlier rule matches, for a kind of traffic, whatever the source port and the ICMP type: the traffic of
    the other rule that is in its ports is then always matched by the earlier rule first. The rule must also match all
    the destinations of the other rule.
    """
    if not any(traffic_kind == kind for traffic_kind, _, _ in get_traffic(earlier['protocol'])):
        return False
    if earlier['protocol'] in ('tcp', 'udp') and (earlier['source_port_min'], earlier['source_port_max']) not in (
            (None, None), FULL_PORT_RANGE):
        return False
    if earlier['protocol'] == 'icmp' and (earlier['icmp_type'] is not None or earlier['icmp_code'] is not None):
        return False
    destination = get_network(earlier['destination'])
    rule_destination = get_network(rule['destination'])
    return destination.version == rule_destination.version and rule_destination.subnet_of(destination)


def _covers_everything(sources, version):
    """
    Whether some networks, together, are all the addresses.
    """
    networks = [network for network in map(get_network, sources) if network is not None and network.version == version]
    return any(network.prefixlen == 0 for network in ipaddress.collapse_addresses(networks))


def get_effective_traffic(rule, earlier_rules):
    """
    The traffic of an allow rule, from every address, that no earlier rule (inbound, allow or deny) matches first.
    """
    version = get_network(rule['source']).version
    effective = []
    for kind, first, last in get_traffic(rule['protocol'], rule['destination_port_min'],
                                         rule['destination_port_max']):
        blockers = [earlier for earlier in earlier_rules if _matches_whole(earlier, rule, kind)]
        points = {first, last + 1}
        for blocker in blockers:
            blocker_first, blocker_last = _span(blocker, kind)
            points |= {blocker_first, blocker_last + 1}
        points = sorted(point for point in points if first <= point <= last + 1)
        for start, end in zip(points, points[1:]):
            covering = [blocker['source'] for blocker in blockers
                        if _span(blocker, kind)[0] <= start and end - 1 <= _span(blocker, kind)[1]]
            if _covers_everything(covering, version):
                continue
            if effective and effective[-1][0] == kind and effective[-1][2] == start - 1:
                effective[-1] = (kind, effective[-1][1], end - 1)
            else:
                effective.append((kind, start, end - 1))
    return effective


def get_network_acl_exposure(rules):
    """
    What the rules of a network ACL let in from the Internet, evaluating the rules in order: they must be in the order
    in which the ACL evaluates them. 'internet_ingress' of the rules is set. The network ACLs are stateless: this is
    the traffic that comes in, the answers are evaluated by the outbound rules.
    """
    exposure = new_exposure()
    inbound = [rule for rule in rules if rule['direction'] == 'inbound']
    for index, rule in enumerate(inbound):
        if rule['action'] != 'allow' or not is_open_to_internet(rule['source']):
            continue
        # A rule for one of the other protocols alone is not evaluated: it is neither allowed nor never matched
        if not get_traffic(rule['protocol']):
            continue
        effective = get_effective_traffic(rule, inbound[:index])
        rule['internet_ingress'] = 'allowed' if effective else 'never_matches'
        if effective:
            add_exposure(exposure, rule['id'], effective)
    return finalize_exposure(exposure)
