# IBM Cloud

Scout Suite support for IBM Cloud is **alpha**. The provider skeleton (authentication, CLI, report generation) and the
IAM and VPC services are available so far; services are added one at a time and are documented here as they land.

## Requirements

- **Python 3.11 or later.** The IBM Cloud SDKs are only installed (and imported) on Python 3.11+, so Scout Suite
  keeps working on Python 3.9 and 3.10 for all the other providers. On older interpreters, `scout.py ibm` stops with
  an error that says so.
- Read-only access to the account to be assessed (see [Required permissions](#required-permissions)).

## Authentication

Scout Suite supports two ways of authenticating. They are mutually exclusive.

### IAM API key (default)

```bash
export IBMCLOUD_API_KEY='<your API key>'
python scout.py ibm
```

The key can also be passed with `--api-key`, but **prefer the environment variable**: command-line arguments are
visible to other users of the machine (for example in `ps` output) and are saved in shell history.

The API key is only kept in memory. It is never written to the report, and authentication errors only report the
exception type and HTTP status.

### Trusted profile

Scout Suite can run without any stored API key from an IBM Cloud compute resource that is linked to a
[trusted profile](https://cloud.ibm.com/docs/account?topic=account-create-trusted-profile).

| Option | Description |
| --- | --- |
| `--trusted-profile-id ID` / `--trusted-profile-name NAME` | The trusted profile to use. Exactly one of the two is required. |
| `--cr-token-file PATH` | File containing the compute resource token. Defaults to the SDK's default locations. Use it for containers (for example IKS or Code Engine). A missing or unreadable file is reported by path. |
| `--vpc-instance` | Get the token from the metadata service of the VPC virtual server instance Scout Suite is running on. |

```bash
# Containers: the compute resource token is in the default location
python scout.py ibm --trusted-profile-name my-scout-profile

# VPC virtual server instance
python scout.py ibm --trusted-profile-id Profile-xxxx --vpc-instance
```

> **Status: untested.** The trusted profile modes are covered by unit tests with mocked SDK objects only. They have
> not yet been validated on a real IBM Cloud compute resource.

### Other options

| Option | Description |
| --- | --- |
| `--account-id ID` | Account ID used to name the report. It is read from the access token of the credentials. The option is only used if the token carries no account ID. If it differs from the account of the token, Scout Suite stops with an error. |
| `-r`, `--regions` / `-xr`, `--exclude-regions` | Regions to scan / to skip. Defaults to the regions that the VPC API lists and the SDK knows. They apply to the regional services (VPC), not to IAM. A name that is not a region that the VPC SDK knows is reported as an error (see [VPC](#vpc-service)). |

## Required permissions

Scout Suite only reads configuration. Use an identity with the minimum access needed. The list below grows with each
supported service.

### IAM

Core, read-only access. Assign these to the identity that Scout Suite uses, on the account:

| Data | Platform role | Service |
| --- | --- | --- |
| Access groups, their members, and the public access setting | Viewer | IAM Access Groups |
| IAM policies (including the Public Access policies) | Viewer | IAM Access Management |
| Users | Viewer | User Management |
| Account settings (MFA, restriction of API key creation) | Viewer | IAM Identity |
| **All the policies**, see below | Viewer | **All Account Management services** (`serviceType=platform_service`) |
| **All the policies**, see below | Viewer | **All Identity and Access enabled services** (`serviceType=service`) |

#### Why Viewer on all the services is needed

The API that lists the policies (`list_v2_policies`) **only returns the policies whose target service the caller can
view**. It does not fail and does not say that it dropped some: the answer is a complete-looking list, and the run
ends with exit code 0. With only the four roles above, most of the policies of the account are missing from the
report, and the findings that depend on them (policies attached to users, administrator policies, policies of the
Public Access group) do not see them.

The two last roles in the table make the caller able to view every service, so that the list is complete. Give them
as two separate policies, one for each group of services, on the whole account: a role that is limited by tags or
conditions, or on a resource group or a single service, does not count. A policy on the account without a type of
service is not counted either, because what it covers is not confirmed by IBM. Viewer is the lowest role: Operator, Editor and Administrator also count, but are not
needed. The service roles (such as Reader) do not.

Scout Suite looks up the policies of the identity that runs it, and of the access groups that it belongs to. If they
do not give Viewer or higher on both groups of services across the account, or if they cannot be read, it records
`policies` as `possibly_incomplete` (see below). The report is then incomplete, and the other findings must not be
trusted to be complete. The owner of the account has this access without any policy: for the owner, the lookup raises
this warning although the list is complete.

Optional access that is **not read-only**. IBM Cloud has no read-only role for it, so Scout Suite works without it
and reports what is missing:

| Data | Role needed | Without it |
| --- | --- | --- |
| API keys of the account (`iam-identity.apikey.list`) | Administrator, Editor or Operator on IAM Identity | The API keys are not listed. |
| MFA status of each user | Administrator on IAM Identity | The users are listed without their MFA status. |

If a call is denied (or fails for any other reason), Scout Suite logs it, continues, and records it in the
**Access Errors** of the IAM service. The `iam-incomplete-data` finding flags it. The run then ends with exit code 200.

#### Data that is missing without an error

The IBM Cloud API does not always fail when the identity lacks the access: it can return less. Scout Suite cannot
tell a missing result from a real one, so it flags the results that are suspicious, as **Access Errors** with the
reason `possibly_incomplete` (which `iam-incomplete-data` also flags, and which does not make the run end with
exit code 200):

| Access error | When |
| --- | --- |
| `policies` | No IAM policy was returned. The API returns an empty list when the identity cannot read the policies. Or, the identity that runs Scout does not have Viewer or higher on both All Account Management services and All Identity and Access enabled services, so the API dropped the policies of the services that it cannot view. Or, its access could not be determined. |
| `users` | One user, or none, was returned. The API can return only the current user. |
| `access_groups` | No access group other than Public Access was returned. The API does not return the groups that the identity cannot view. |
| `public_access_policies` | Public access is enabled, and neither the policies nor the policies of the Public Access group were returned. Or, public access is enabled or unknown, and the identity that runs Scout does not have Viewer or higher on All Identity and Access enabled services (the policies of the Public Access group are on the services, such as the buckets of Cloud Object Storage), or its access could not be determined: even if some policies were returned. |

**Partial omissions cannot be detected.** If the identity sees some of the users, groups or policies but not all of
them, the result is not suspicious, and the findings are computed on what was returned, as if it were everything.
A finding that is not reported does not prove that the account has no such problem. Use an identity that can see
everything for the scan, and do not take the absence of findings, or a report without access errors, as proof of
compliance.

If the policies or the access groups of the identity that runs Scout cannot be read, that is recorded as an access error
too (`identity_policies`, `identity_access_groups`).

#### What was validated against a real account

Confirmed on a real test account:

- the account ID taken from the access token,
- the pagination of the policies,
- the listing of the API keys with `scope=account`,
- the MFA status of each user, with the Administrator role on IAM Identity,
- the `iam_id` filter of the policies, for a user and for a service ID,
- the lookup of the access groups of the identity that runs Scout, with static membership,
- the coverage check of the policies of the identity that runs Scout, with narrow roles (the policies are flagged as
  possibly incomplete) and with full access given through an access group.

**Not confirmed yet:**

- the Public Access policies,
- the policies that are limited by tags or by conditions,
- the account based MFA,
- the login with a trusted profile (and its IAM ID, which Scout Suite reads from the token),
- the membership of the identity that runs Scout in access groups through dynamic rules (the lookup uses
  `membership_type=all`, which was only confirmed for static membership).

### VPC

Read-only access to VPC Infrastructure Services (the service name in IAM is `is`). Assign this to the identity that
Scout Suite uses, on the account:

| Data | Platform role | Service | IAM action |
| --- | --- | --- | --- |
| VPCs | Viewer | VPC Infrastructure Services | `is.vpc.vpc.list` |
| Subnets | Viewer | VPC Infrastructure Services | `is.subnet.subnet.list` |
| Security groups and their rules | Viewer | VPC Infrastructure Services | `is.security-group.security-group.read` (security groups have no `list` action) |
| Network ACLs and their rules | Viewer | VPC Infrastructure Services | `is.network-acl.network-acl.list` |
| Virtual server instances | Viewer | VPC Infrastructure Services | `is.instance.instance.list` |
| Floating IPs | Viewer | VPC Infrastructure Services | `is.floating-ip.floating-ip.list` |
| Public gateways | Viewer | VPC Infrastructure Services | `is.public-gateway.public-gateway.list` |

These are the actions that
[the IBM documentation](https://cloud.ibm.com/docs/iam?topic=iam-iam-service-roles-actions) maps to the platform
roles Administrator, Editor, Operator and **Viewer**. Viewer is the lowest of them, so it is the one to give: Operator,
Editor and Administrator also work, but are not needed. The service roles (such as Reader) do not give these
actions. The access can be given on all the resources of the service in one policy; see
[Identity and access for VPC](https://cloud.ibm.com/docs/vpc?topic=vpc-iam-getting-started). As the IBM documentation
says, access to a container resource does not give access to its subresources (access to a VPC does not give access to
its subnets), so a policy that is limited to some resources does not give the access that is needed to read all the
resources. If a call fails with an unknown resource group, also give Viewer on resource groups.

Scout Suite never changes anything. To check its own access (see below), it also reads the policies of the identity
that runs it and of its access groups, with the access that is listed for IAM (Viewer on IAM Access Groups and on IAM
Access Management).

#### Data that may be missing without an error (VPC)

**The VPC list calls return only the resources that the caller can view, without an error, as the IAM policy API
does, and their `total_count` is filtered in the same way** (this was seen on a real account). The total therefore
cannot show that something is missing, and Scout Suite does not assume that an answer is complete. It looks up the policies of the identity that runs it, and of the access groups that it
belongs to (the same lookup as for IAM, done once), and records `vpc_access` as `possibly_incomplete` unless they give
Viewer or higher on the **whole** VPC Infrastructure Services service in the account: a policy on the service by its
name (`is`), or on all the Identity and Access enabled services (`serviceType=service`). A policy that is limited by a
resource group, a resource type, a resource, tags or a condition does not count, because the lists would then only
have a part of the resources. If the policies could not be read, or the identity that runs Scout is not known, it
records `vpc_access_unknown`. The owner of the account has this access without any policy: for the owner, the lookup
raises this warning although the lists are complete.

The `vpc-incomplete-data` finding flags it. As for IAM, the other findings were computed on what was returned: **a
finding that is not reported is not a pass**, and a report that has this warning must not be taken as complete.

### VPC access errors

| Access error | Reason | When |
| --- | --- | --- |
| `<region>_<collection>` (for example `eu-de_floating_ips`) | `access_denied` (HTTP 401 or 403) or `error` | A list could not be read in a region (all the pages are followed; if a later page fails, the items of the previous pages are kept and the data is flagged as partial). The run ends with exit code 200. |
| `<region>_security_groups`, `<region>_network_acls` | `error` | The API returned a rule that Scout Suite cannot understand (see below). |
| `regions` | `error` | A name given to `--regions` or `--exclude-regions` is not a region that the VPC SDK knows. The name is ignored. The run ends with exit code 200. |
| `regions_list` | `error` | The list of regions of the API could not be read (or was empty). The regions of the SDK are read, and the ones that the API does not list may fail. The run ends with exit code 200. |
| `regions_not_scanned` | `error` | The API lists a region that the SDK does not know, so it was not scanned (update the `ibm-vpc` package). The run ends with exit code 200. |
| `vpc_access`, `vpc_access_unknown` | `possibly_incomplete` | See above. |

## IAM service

### Collected data

| Resource | Content |
| --- | --- |
| `users` | The users of the account, their state, their groups, and their MFA status (only for active IBMid users): its type, whether it is required, and the methods that are required. |
| `user_mfa` | The MFA requirement of the users whose MFA status was read. **The MFA rules only check these users**, so a user that cannot have a status, or whose status could not be read, is not counted as checked. |
| `access_groups` | The groups, and their members. The members of the public access group are not listed. |
| `policies` | The IAM policies, with the type of their subject (user, access group, service ID, ...), the roles, the resources and the access management tags. A policy that has tags is not on all the resources. |
| `public_access_policies` | The policies of the public access group. Only fetched if public access is enabled, or if the setting is unknown. |
| `api_keys` | The user and service ID API keys of the account: identifiers and dates only. **The key itself is never read or saved.** The last use of a key is not collected: the list of keys does not return it, and the API only gives it for a single key. |
| `account_settings` | MFA requirement, restriction of API key creation, and whether public access is enabled. |
| `access_errors` | What could not be read (or may not have been read, `possibly_incomplete`), why, and the access that is needed. |

Every list call follows the pages of the API until the last one. If a page fails, the items of the previous pages
are kept and the data is flagged as partial.

### Findings

| Finding | Level | Description |
| --- | --- | --- |
| `iam-account-mfa-not-enforced` | danger | The account does not require MFA for its users. |
| `iam-user-mfa-not-enforced` | danger | A user has no MFA requirement. With the account based MFA, it is flagged if no multifactor method (TOTP, Verisign) is required: security questions alone are not MFA. |
| `iam-user-mfa-not-compliant` | warning | A user is required to use MFA, and does not comply. |
| `iam-api-key-not-rotated` | warning | An enabled API key that is older than 90 days. Expired and disabled keys are not checked. |
| `iam-api-key-creation-not-restricted` | warning | Every user can create user API keys (service ID keys are not affected). |
| `iam-policy-attached-to-user` | warning | A policy is assigned directly to a user rather than to an access group. |
| `iam-policy-account-wide-administrator` | danger | A policy gives the Administrator role on all the resources of the account, or on all the IAM account management services, to a user, a service ID, a trusted profile, or an identity that is not known. |
| `iam-policy-account-wide-administrator-access-group` | warning | The same, to an access group. It also matches legitimate administrator groups, whose members should be reviewed. |
| `iam-public-access-enabled` | warning | Public access is enabled for the account. |
| `iam-public-access-group-has-policy` | danger | A policy gives access to the public access group, that is, to anyone. |
| `iam-incomplete-data` | warning | Some IAM data could not be read, or may not have been (`possibly_incomplete`), so the other findings are incomplete. |

**Administrator on all the IAM account management services** (the `service_group_id` `IAM`, which includes IAM
Identity, IAM Access Management, IAM Access Groups and User Management) is flagged like Administrator on all the
resources. The IBM documentation says that this role gives "all administrator role actions for IAM services"
([Assigning access to account management services](https://cloud.ibm.com/docs/iam?topic=iam-account-services)),
and that to assign access to account management services one must be Administrator on the specific service or on all
the account management services, and that the Administrator role delegates the granting and revoking of administrator
access of the account ([FAQ about IAM](https://cloud.ibm.com/docs/iam?topic=iam-iamfaq)). IAM Access Management
is the service that holds the policies, so this role allows to grant access to others. The documentation does not say
it in one sentence for the group of IAM services: this is deduced from the two pages.

References: [MFA](https://cloud.ibm.com/docs/iam?topic=iam-enablemfa),
[API keys](https://cloud.ibm.com/docs/iam?topic=iam-manapikey),
[least privilege](https://cloud.ibm.com/docs/iam?topic=iam-least-privilege),
[public access](https://cloud.ibm.com/docs/account?topic=account-public).

### Limitations

- The MFA status is only read for active IBMid users: users of the classic infrastructure realm and users that are
  not active have none. They are not checked by the MFA rules, and they are not counted as checked. If no MFA status
  could be read, the MFA rules show 0 checked items, which is not a pass: see the access errors.
- A MFA status that does not say whether MFA is required is missing data (an access error), not a user without MFA.
- The access management tags of a policy are shown, but they are not interpreted.
- Partial omissions of the API cannot be detected (see above).
- The type of a policy subject is taken from the prefix of its IAM ID. An unknown prefix is `unknown`, unless the ID
  belongs to a listed user.
- There are no findings yet for trusted profiles or service IDs, for unused API keys, or for session and
  expiration settings.
- When access to the MFA status is denied, the other users are not requested: the denial is the same for all of them.
  The other errors are retried for each user.
- A failed call is logged with the exception type and the HTTP status only, never with the message, because the
  message is not known to be free of secrets.

## VPC service

The VPC API is regional: Scout Suite reads each region on its own endpoint (the endpoints of the SDK, never an address
that an answer gives, so the credentials are not sent to an address that comes from an answer) and uses the API
version `2026-10-06`, which is set explicitly so that a new version of the SDK does not change what the API returns.
If a region fails, the failure is recorded, and the other regions are read.

**Which regions are read.** The SDK has regions that the API does not list for the account (at the time of writing,
`in-che` and `in-mum`: they answer with an access error even to an identity that has Viewer on all of VPC), so the
regions are decided with the list of the API (`list_regions`), and are always read at the endpoints of the SDK:

| Case | What Scout Suite does |
| --- | --- |
| No `--regions`: the region is in the SDK and in the list of the API | It is read. |
| No `--regions`: the region is in the SDK and **not** in the list of the API | It is not read, and it is logged, without an error: it is not available to the account. |
| No `--regions`: the region is in the list of the API and **not** in the SDK | It is not read, and it is recorded as the `regions_not_scanned` error, because the data of the region is missing. |
| The region is named with `--regions` | It is read, whatever the API lists, and a failure is reported. A name that the SDK does not know is the `regions` error. |
| The list of the API cannot be read | The error `regions_list` is recorded, and the regions of the SDK are read. |

`--exclude-regions` removes regions from all these cases.

### Collected data

The data is flat: each resource has its `region`.

| Resource | Content |
| --- | --- |
| `regions` | The regions that were read, with the number of resources in each, and what could be read: `scanned`, `incomplete` (some lists failed) or `failed` (all of them). |
| `vpcs` | The VPCs, and their default security group, network ACL and routing table. |
| `subnets` | The subnets, their zone, network ACL and public gateway. |
| `security_groups` | The security groups, their rules, the resources that use them (`targets`), whether it is the default one of its VPC (`is_default`), whether nothing uses it (`unused`), and what the rules let in from the Internet (`internet_exposure`). |
| `network_acls` | The network ACLs, their subnets, their rules **in the order in which they are evaluated**, whether it is the default one of its VPC, and what the rules let in from the Internet (`internet_exposure`). |
| `instances` | The virtual server instances, their network interfaces, their security groups, and their floating IPs (`has_floating_ip`). |
| `floating_ips` | The floating IPs, what they are attached to, the instance that has them, and, if there is none, whether the owner is not an instance or is not known (`owner_status`, `unlinked`). |
| `public_gateways` | The public gateways. |
| `access_errors` | What could not be read, or may not have been read (`possibly_incomplete`), why, and the access that is needed. |

### Findings

| Finding | Level | Description |
| --- | --- | --- |
| `vpc-security-group-open-all-to-internet` | danger | A security group has an inbound rule that allows all the ports (all the protocols, or all the ports of TCP or UDP) from the Internet (`0.0.0.0/0`). |
| `vpc-security-group-open-sensitive-ports-to-internet` | danger | A security group allows from the Internet a port that is used to administer a server or by a database (22, 23, 445, 1433, 1521, 3306, 3389, 5432, 5900, 6379, 9200, 11211, 27017). |
| `vpc-network-acl-open-all-to-internet` | warning | A network ACL has an allow rule for all the ports from the Internet, that is not preceded by rules that always match first. |
| `vpc-network-acl-open-sensitive-ports-to-internet` | warning | The same, for the ports that are listed above. |
| `vpc-default-security-group-allows-internet-inbound` | warning | The default security group of a VPC allows inbound traffic from the Internet. It is applied to the resources that are created without a security group. |
| `vpc-default-network-acl-allows-internet-inbound` | warning | The default network ACL of a VPC allows inbound traffic from the Internet. It is used by the subnets that are created without an ACL. |
| `vpc-instance-has-floating-ip` | warning | An instance has a floating IP, on a network interface or on the virtual network interface of a network attachment: it is reachable from the Internet on what its security groups and the ACL of its subnet allow. |
| `vpc-floating-ip-without-instance` | warning | A floating IP is attached to a network interface or to a virtual network interface, and no instance that was read has it. The owner can be a bare metal server (the API gives its interface the type `network_interface`, as for an instance), a virtual network interface that is not on an instance, or an instance that the identity cannot view. What it exposes is not checked by the other findings. If the instances of the region could not be read, the owner is shown as unknown, because it may be an instance. A floating IP of a public gateway, and one that is not attached, are not reported. |
| `vpc-security-group-unused` | warning | A security group that is not the default one of its VPC is not used by any resource. |
| `vpc-incomplete-data` | warning | Some VPC data could not be read, or may not have been (`possibly_incomplete`), so the other findings are incomplete. |

The levels of the ACL findings are lower than the ones of the security groups because the traffic that an ACL allows
is also filtered by the security groups. The findings overlap, on purpose: for example, a default security group that
allows everything from the Internet is reported by `vpc-security-group-open-all-to-internet` and by
`vpc-default-security-group-allows-internet-inbound`, because the second one is about what is applied to resources by
default. A security group that allows all the ports is not also reported by the sensitive ports finding.

References: [security groups](https://cloud.ibm.com/docs/vpc?topic=vpc-using-security-groups),
[network ACLs](https://cloud.ibm.com/docs/vpc?topic=vpc-using-acls),
[floating IPs](https://cloud.ibm.com/docs/vpc?topic=vpc-fip-about),
[public gateways](https://cloud.ibm.com/docs/vpc?topic=vpc-about-public-gateways),
[default security group](https://cloud.ibm.com/docs/vpc?topic=vpc-updating-the-default-security-group),
[security in your VPC](https://cloud.ibm.com/docs/vpc?topic=vpc-security-in-your-vpc).

### How the exposure is evaluated

**Open to the Internet** means the remote (or the source of an ACL rule) is the whole address space, `0.0.0.0/0` (or
`::/0`). A larger part of it (`0.0.0.0/1`), one address, or another security group is not open to the Internet.

**Security groups** only have allow rules, which are all evaluated, so their order does not matter, and they are
stateful: the replies need no rule. A rule counts if it is inbound and its remote is the Internet. The protocols
`any` and `icmp_tcp_udp`, and TCP or UDP without ports, are all the ports. A rule for ICMP alone, or for another
protocol alone (for example `gre`), is an inbound rule from the Internet (it makes `inbound_from_internet` true, which
the default security group finding uses), but is neither all the ports nor a sensitive port. The ports are all open
(`all`) only if the whole range of TCP or UDP is allowed: traffic of another kind (ICMP or other protocols) never
makes it true.

**Protocols.** Only the values of the protocol enum of the SDK are understood (`any`, `icmp`, `icmp_tcp_udp`, `tcp`,
`udp`, the named protocols such as `gre`, and `number_0` to `number_255`). A rule with any other protocol is a rule
that Scout Suite does not understand, as for any other unexpected value: it is recorded as an
`<region>_security_groups` or `<region>_network_acls` error, and the ACL that has it is not evaluated.

**Network ACLs** are stateless (the replies need their own rule) and the rules are evaluated in order: the first rule
that matches decides. Scout Suite orders the rules with the `before` link that the API gives for each rule, and
evaluates the inbound rules in that order. It does not flag an allow rule from the Internet that earlier rules always
match first (for example, a deny rule for everything, or for the same ports), and it shows such a rule as
`never_matches` in the report. If the order cannot be established (the rules do not form one chain), or one rule cannot
be understood, the ACL is not evaluated: it has `evaluated: false` and is reported as an error in the access errors.

An earlier rule counts as matching first only if it matches **every** packet that the later rule matches, for a kind of
traffic (TCP, UDP, ICMP, other): its destination contains the destination of the later rule, it has no source port
range and, for ICMP, no type or code. Its sources, alone or together, must be the whole address space. If only a part of
the ports is denied before, the ports that are not denied stay allowed, and are evaluated (for example, a deny of
the ports 1 to 1000 before an allow of all the ports leaves the ports above 1000 allowed, which is reported if one of
them is sensitive). When a deny rule only covers a part of the Internet, the allow rule is still flagged. The same
rules as for the security groups apply to what an allow rule lets in: if the TCP and UDP ports were denied before an
`any` rule, what is left is traffic of other kinds, so `inbound_from_internet` stays true but the ports are not all
open.

### Limitations

- **Only part of this service was validated against a real account** (see the list below). The API fields, the allowed
  values and the pagination were verified in the source of the `ibm-vpc` SDK (0.36.1) and in the IBM documentation,
  and the code is tested with fake clients.
- The exposure to the Internet is what the rules allow. Scout Suite does not check what listens on a port, nor routing
  tables, VPNs, transit gateways or load balancers. A security group rule that allows the Internet is reported even if
  the resource has no public address, and a floating IP is reported even if the security groups do not let anything in.
- The rules of an ACL for the protocols that are not ICMP, TCP or UDP (for example `gre`) are not evaluated (they have no
  port; only `any` matches them, together with all the protocols), and do not set `internet_ingress`. Security group
  rules for them do not make a finding.
- An ACL rule only counts as exposure if its source is `0.0.0.0/0` (`::/0`): a source that is large but not the whole
  space (for example `0.0.0.0/1`) is not reported.
- Only the inbound rules are evaluated. Outbound rules are shown in the report, but no finding uses them.
- The `targets` of a security group are given by the API for resources of every type, so a group that is only used by
  a load balancer is not reported as unused. Instances are linked to their security groups and floating IPs through
  their network interfaces and through the virtual network interfaces of their network attachments. Bare metal
  servers, VPN gateways, load balancers, endpoint gateways, and the virtual network interfaces that are not on an
  instance are not collected, so a floating IP that is attached to them has no instance, and does not make an
  instance finding. A floating IP on a `network_interface` or a `virtual_network_interface` that no collected instance
  has makes the `vpc-floating-ip-without-instance` finding instead (the API gives the interface of a bare metal server
  the same type, `network_interface`, as the one of an instance, so the type alone cannot tell them apart). The owner
  is then a bare metal server, a virtual network interface that is not on an instance, or **an instance that the
  identity cannot view**, because the instance list leaves it out without an error. If the instances of the region
  could not be read, the owner is shown as unknown.
- A **public gateway** gives a subnet outbound access to the Internet and nothing else: it is shown, but never reported
  as an inbound exposure. A floating IP whose target is a public gateway is not an instance's floating IP.
- The default security group and the default network ACL are the ones that the VPC says it has. If the VPCs could not
  be read, `is_default` is not known (it is empty, not false), and the findings that need it do not report anything: see
  the access errors.
- `unused` is only known if the API returned the targets of the security group. A security group that was not read is
  never reported as unused.
- A failed call is logged with the exception type and the HTTP status only, never with the message.
- A region that was added to the API later than the installed SDK version is not read until the SDK is updated, and
  it is reported (`regions_not_scanned`).
- The pages of a list are not a snapshot, and the API does not keep one order for some lists (the public gateways): an
  item can be on two pages, or on none. Each item is kept once, and after every list the number of different IDs is
  compared with the `total_count` of the API. If there are fewer, or if the total is not given, the collection is
  recorded as partial (`incomplete`), like a page that could not be read. The total is filtered like the list, so it
  does not show what the caller cannot view (see above).

### Confirmed and not confirmed against a real account

Only these facts were seen on a real account:

- The VPC list calls return only what the caller can view, without an error, and `total_count` is filtered in the same
  way, so the access check is needed.
- `limit=100` is accepted.
- The rules that the API embeds in the lists of security groups and of network ACLs are complete.
- The `before` chain of the ACL rules matches the order of the API.
- Floating IPs on the virtual network interfaces of instances.

**Not confirmed:**

- Floating IPs on the older network interfaces of instances.
- Network ACLs that are not the default one.
- IPv6.
- Protocols other than `any`, `icmp_tcp_udp`, `tcp`, `udp` and `icmp`.

## Dependencies

IBM Cloud packages are pinned in `requirements.txt`, with `python_version >= '3.11'` markers. The following
deviations from the usual "latest stable version" policy are deliberate:

- `python-dateutil` is relaxed from `<2.8.1,>=2.1` to `>=2.9,<3`, because the IBM Cloud SDKs require 2.9 or later.
- `ibm-cloud-sdk-core` and `ibm-platform-services` are held below their latest releases so that the IBM packages
  can be installed together.
- `ibm-cos-sdk` 2.16.2 is IBM's official Cloud Object Storage SDK; its latest release is older than six months.
- `ibm-cos-sdk-config` is **not** used: its latest release (2.2.0) is a source distribution whose `setup.py` imports
  `pkg_resources`, so it cannot be installed with current setuptools. Cloud Object Storage bucket configuration will
  be read through the Resource Configuration REST API instead.
