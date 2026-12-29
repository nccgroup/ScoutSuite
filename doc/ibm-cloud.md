# IBM Cloud

Scout Suite support for IBM Cloud is **alpha**. The provider skeleton (authentication, CLI, report generation) and the
IAM service are available so far; services are added one at a time and are documented here as they land.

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
| `-r`, `--regions` / `-xr`, `--exclude-regions` | Regions to scan / to skip. Defaults to all regions. |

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
| `policies` | No IAM policy was returned. The API returns an empty list when the identity cannot read the policies. |
| `users` | One user, or none, was returned. The API can return only the current user. |
| `access_groups` | No access group other than Public Access was returned. The API does not return the groups that the identity cannot view. |
| `public_access_policies` | Public access is enabled, and neither the policies nor the policies of the Public Access group were returned. |

**Partial omissions cannot be detected.** If the identity sees some of the users, groups or policies but not all of
them, the result is not suspicious, and the findings are computed on what was returned, as if it were everything.
A finding that is not reported does not prove that the account has no such problem. Use an identity that can see
everything for the scan, and do not take the absence of findings, or a report without access errors, as proof of
compliance.

The scan was **not validated against a real account yet**. The permissions above come from the IBM Cloud
documentation, and the behaviour of the MFA status, API key (`scope=account`), and Public Access policy listing calls
still has to be confirmed.

## IAM service

### Collected data

| Resource | Content |
| --- | --- |
| `users` | The users of the account, their state, their groups, and their MFA status (only for active IBMid users): its type, whether it is required, and the methods that are required. |
| `user_mfa` | The MFA requirement of the users whose MFA status was read. **The MFA rules only check these users**, so a user that cannot have a status, or whose status could not be read, is not counted as checked. |
| `access_groups` | The groups, and their members. The members of the public access group are not listed. |
| `policies` | The IAM policies, with the type of their subject (user, access group, service ID, ...), the roles, the resources and the access management tags. A policy that has tags is not on all the resources. |
| `public_access_policies` | The policies of the public access group. Only fetched if public access is enabled, or if the setting is unknown. |
| `api_keys` | The user and service ID API keys of the account: identifiers and dates only. **The key itself is never read or saved.** |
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
| `iam-policy-account-wide-administrator` | danger | A policy gives the Administrator role on all the resources of the account to a user, a service ID, a trusted profile, or an identity that is not known. |
| `iam-policy-account-wide-administrator-access-group` | warning | The same, to an access group. It also matches legitimate administrator groups, whose members should be reviewed. |
| `iam-public-access-enabled` | warning | Public access is enabled for the account. |
| `iam-public-access-group-has-policy` | danger | A policy gives access to the public access group, that is, to anyone. |
| `iam-incomplete-data` | warning | Some IAM data could not be read, or may not have been (`possibly_incomplete`), so the other findings are incomplete. |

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
- A failed call is logged with the exception type and the HTTP status only, never with the message, because the
  message is not known to be free of secrets.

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
