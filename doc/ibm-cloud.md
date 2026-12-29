# IBM Cloud

Scout Suite support for IBM Cloud is **alpha**. Only the provider skeleton (authentication, CLI, report generation)
is available so far; services are added one at a time and are documented here as they land.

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

| Service | Suggested access |
| --- | --- |
| _none yet_ | Authentication only requires a valid identity. |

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
