"""Names shared by the CloudFormation template, the CLI, the janitor's configuration and (later)
host leases, so that a tag or parameter is spelled in one place.

The janitor reads its tag keys from its environment, which the template fills in from here; it
imports nothing from this package, since only its own module is deployed to Lambda.
"""

# Bump the major version for a change that a driver built against the previous template can't
# work with (a resource it relies on removed or renamed, a permission narrowed); such a change is
# deployed as a maintenance operation. Minor versions are additive and deploy directly.
TEMPLATE_VERSION = (1, 10)
# The first template whose janitor reclaims abandoned host-image drafts (through image records);
# baking needs at least this, whatever the major version says.
IMAGE_LIFECYCLE_VERSION = (1, 2)
# The first template whose driver role may create and manage artifact repositories and whose
# janitor fails artifacts that a writer abandoned; preparing images through ECR needs it.
REGISTRY_VERSION = (1, 4)
# The first template whose runtime DNS firewall answers the names that allowed names redirect to
# (ECR's layer bucket is a CNAME to a regional S3 name), including when a host's resolver asks
# for that S3 name directly; runtime hosts' pulls fail intermittently without it.
RUNTIME_PULL_VERSION = (1, 8)
# The first template whose janitor abandons stale pending pins, cleans artifacts' references and
# writes the reclamation report; pinning needs it.
PINS_VERSION = (1, 6)

DEFAULT_STACK = "behaviors-ec2"


def storage_stack(stack: str) -> str:
    """The stack holding `stack`'s buckets: its records and the janitor packages. `destroy`
    deletes the main stack and leaves this one; the main stack imports from it, never the other
    way round."""
    return f"{stack}-storage"


def export_name(storage: str, output: str) -> str:
    """The name under which storage stack `storage` exports `output` to its main stack."""
    return f"{storage}-{output}"


# Tags on every resource a lease creates. Tags are applied at creation, so a resource whose
# creation reply was lost can still be found by them.
TAG_MANAGED = "behaviors:managed"  # value "true"
TAG_STACK = "behaviors:stack"
TAG_LEASE = "behaviors:lease"
TAG_OWNER = "behaviors:owner"
TAG_EXPIRES_AT = "behaviors:expires-at"  # ISO 8601 UTC, fixed at launch
TAG_CREATED_AT = "behaviors:created-at"  # ISO 8601 UTC

# Host images. An image's state is decided by its bake's image record (in the records bucket,
# under IMAGE_RECORDS_PREFIX, changed only by conditional writes), never by tags; the janitor
# module documents the states and the cleanup they drive. The image-state tag mirrors the record
# for people reading the console.
IMAGE_RECORDS_PREFIX = "images/"
# Registry artifacts' records (see `artifacts`); the janitor fails writers that ran out of time.
ARTIFACT_RECORDS_PREFIX = "artifacts/"
PIN_RECORDS_PREFIX = "pins/"
RECLAMATION_REPORT_KEY = "reports/reclamation.json"
# Pin states; `pending` and `active` keep artifacts, the others don't (nor does an `active` pin
# past its expiry).
PIN_PENDING = "pending"
PIN_ACTIVE = "active"
PIN_ABANDONED = "abandoned"
PIN_RELEASED = "released"
# Allowance for clock differences between drivers and the janitor in pin deadlines and expiry.
PIN_SKEW_MINUTES = 2
# How long an unused artifact stays cached before reclamation may take it.
CACHE_TTL_DAYS = 7
# How long a released, abandoned or expired pin's record stays before the janitor deletes it.
PIN_GRACE_DAYS = 7
# Where the janitor's own metrics go (one dimension: the stack).
METRICS_NAMESPACE = "behaviors-ec2"
METRIC_INCOMPLETE_PHASES = "IncompleteMaintenancePhases"
METRIC_PHASE_INCOMPLETE = "MaintenancePhaseIncomplete"
IMAGE_DRAFT = "draft"
IMAGE_PUBLISHED = "published"
IMAGE_RECLAIMING = "reclaiming"
IMAGE_RECLAIMED = "reclaimed"
IMAGE_RETAINING = "retaining"
IMAGE_RETAINED = "retained"
TAG_IMAGE_STATE = "behaviors:image-state"
TAG_BAKE = "behaviors:bake"  # the bake that made an image or snapshot, unique per bake
# The installation that owns an image or snapshot: the UUID in its stack's ID, which a stack
# created again under the same name doesn't share. Cleanup selects by it, never by stack name.
TAG_INSTALLATION = "behaviors:installation"
# What makes an image or snapshot an installation's to clean up; retention removes these.
OWNERSHIP_TAGS = (TAG_INSTALLATION, TAG_STACK, TAG_MANAGED)
# How long the janitor keeps checking a reclaimed record for resources that appeared late.
RECLAIMED_REVISIT_HOURS = 24

# Main-stack parameters.
PARAM_STORAGE_STACK = "StorageStack"  # the storage stack whose exports the main stack imports
PARAM_JANITOR_KEY = "JanitorKey"
PARAM_ECR_ENDPOINTS = "EcrEndpoints"  # "on" | "off"
PARAM_MAINTENANCE = "Maintenance"  # "true" | "false"
PARAM_MAINTENANCE_NOTE = "MaintenanceNote"  # who began maintenance, when, and why
PARAM_RECLAMATION = "Reclamation"  # "report" | "delete"
PARAM_ALARM_EMAIL = "AlarmEmail"  # "" for no notifications

# Main-stack outputs.
OUTPUT_TEMPLATE_VERSION = "TemplateVersion"
OUTPUT_RUNTIME_SUBNETS = "RuntimeSubnets"  # comma-separated
OUTPUT_BUILD_SUBNETS = "BuildSubnets"  # comma-separated
OUTPUT_RUNTIME_VPC = "RuntimeVpc"
OUTPUT_BUILD_VPC = "BuildVpc"
OUTPUT_ENDPOINT_SECURITY_GROUP = "EndpointSecurityGroup"
OUTPUT_RECORDS_BUCKET = "RecordsBucket"
OUTPUT_RUNTIME_POLICY = "RuntimePolicy"
OUTPUT_DRIVER_ROLE = "DriverRole"
OUTPUT_PULL_ROLE = "PullRole"
OUTPUT_BUILD_PUSH_ROLE = "BuildPushRole"
OUTPUT_CHECKPOINT_PUSH_ROLE = "CheckpointPushRole"
OUTPUT_HEARTBEAT_PARAMETER = "JanitorHeartbeatParameter"
OUTPUT_INSTALLATION_ID = "InstallationId"

# Storage-stack outputs (exported; the main stack re-exposes the records bucket and installation
# ID among its own outputs). OUTPUT_RECORDS_BUCKET and OUTPUT_INSTALLATION_ID are shared.
OUTPUT_DEPLOYMENT_BUCKET = "DeploymentBucket"
# A tag on the storage stack, set by `destroy` (and waited for) before it removes anything: the
# installation is being torn down, and setup must not reuse its storage.
TAG_RETIRED = "behaviors:retired"

# Address ranges. Docker's own default address pools on our hosts are set elsewhere in 10.x
# (see the AMI's daemon.json), so these must not overlap them.
RUNTIME_VPC_CIDR = "10.42.0.0/16"
BUILD_VPC_CIDR = "10.43.0.0/16"
AVAILABILITY_ZONES = 2

# ECR repositories are created at runtime under these prefixes.
ARTIFACT_REPOSITORY_PREFIX = "behaviors/artifacts"
CHECKPOINT_REPOSITORY_PREFIX = "behaviors/checkpoints"

JANITOR_HANDLER = "janitor.handle"
JANITOR_RATE_MINUTES = 5
# How long a security group a lease created may outlive its instance before the janitor deletes
# it; covers the gap between a launch call and its instance appearing in listings.
ORPHAN_GRACE_MINUTES = 30
