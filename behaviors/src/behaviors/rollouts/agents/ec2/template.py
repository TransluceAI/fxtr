"""The CloudFormation templates `behaviors-ec2 setup` deploys, built as dictionaries.

Two stacks per account and Region:

* the storage stack: the buckets (the records, and the janitor's code packages, uploaded by
  content hash before the main stack is deployed), exported to the main stack together with the
  installation's ID. `destroy` leaves it in place, so stored data is never deleted by teardown;
* the main stack: the runtime and build VPCs, the DNS firewall that limits the runtime VPC to the
  names its hosts need, the registry endpoints, the IAM a driver and its registry tokens need,
  and the janitor with its schedule, logs, dead-letter queue and alarms. It imports what it needs
  from the storage stack, which CloudFormation then won't let anyone delete first.

Nothing here depends on the stack's name: tag conditions use `AWS::StackName`, so the same
template serves any number of installations.
"""

import json
from typing import Any

from behaviors.rollouts.agents.ec2 import names

Template = dict[str, Any]


def ref(name: str) -> dict[str, Any]:
    return {"Ref": name}


def get_att(resource: str, attribute: str) -> dict[str, Any]:
    return {"Fn::GetAtt": [resource, attribute]}


def sub(text: str) -> dict[str, Any]:
    return {"Fn::Sub": text}


def _if(condition: str, then: Any, otherwise: Any = None) -> dict[str, Any]:
    return {
        "Fn::If": [condition, then, otherwise if otherwise is not None else ref("AWS::NoValue")]
    }


def _name_tag(name: str) -> list[dict[str, Any]]:
    return [{"Key": "Name", "Value": sub(f"${{AWS::StackName}}-{name}")}]


def _policy(*statements: Any) -> dict[str, Any]:
    return {"Version": "2012-10-17", "Statement": list(statements)}


def _tls_only(bucket: str) -> dict[str, Any]:
    return {
        "Type": "AWS::S3::BucketPolicy",
        "Properties": {
            "Bucket": ref(bucket),
            "PolicyDocument": _policy(
                {
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:*",
                    "Resource": [
                        get_att(bucket, "Arn"),
                        sub(f"${{{bucket}.Arn}}/*"),
                    ],
                    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                }
            ),
        },
    }


def _private_bucket(*, versioned: bool) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True,
            "BlockPublicPolicy": True,
            "IgnorePublicAcls": True,
            "RestrictPublicBuckets": True,
        },
        "BucketEncryption": {
            "ServerSideEncryptionConfiguration": [
                {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
            ]
        },
        "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
    }
    if versioned:
        properties["VersioningConfiguration"] = {"Status": "Enabled"}
    # Retained: `destroy` never deletes the storage stack, and if someone deletes it by hand, its
    # buckets and their data stay (to be emptied and deleted explicitly, as `destroy`'s report
    # explains). Deleting the stack then also doesn't depend on s3:DeleteBucket, which
    # organization policies often deny.
    return {
        "Type": "AWS::S3::Bucket",
        "DeletionPolicy": "Retain",
        "UpdateReplacePolicy": "Retain",
        "Properties": properties,
    }


def _own_installation_id() -> Any:
    """The UUID at the end of this stack's ID (arn:...:stack/<name>/<uuid>): unique to this
    creation of the stack, so a later stack with the same name is a different installation."""
    return {"Fn::Select": [2, {"Fn::Split": ["/", ref("AWS::StackId")]}]}


def storage_template() -> Template:
    """The storage stack: the records bucket and the deployment bucket (janitor packages, keyed by
    content hash and kept, so an earlier template can be rolled back to), and the installation's
    ID, which stays readable here after the main stack is gone. Its outputs are exported for the
    main stack; it depends on nothing there."""

    def exported(output: str, value: Any) -> dict[str, Any]:
        return {"Value": value, "Export": {"Name": sub(f"${{AWS::StackName}}-{output}")}}

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "behaviors-ec2 storage: records and janitor code packages",
        "Resources": {
            "RecordsBucket": _private_bucket(versioned=False),
            "RecordsBucketPolicy": _tls_only("RecordsBucket"),
            "DeploymentBucket": _private_bucket(versioned=True),
            "DeploymentBucketPolicy": _tls_only("DeploymentBucket"),
        },
        "Outputs": {
            names.OUTPUT_RECORDS_BUCKET: exported(
                names.OUTPUT_RECORDS_BUCKET, ref("RecordsBucket")
            ),
            names.OUTPUT_DEPLOYMENT_BUCKET: exported(
                names.OUTPUT_DEPLOYMENT_BUCKET, ref("DeploymentBucket")
            ),
            names.OUTPUT_INSTALLATION_ID: exported(
                names.OUTPUT_INSTALLATION_ID, _own_installation_id()
            ),
        },
    }


def _imported(output: str) -> Any:
    """A storage-stack export, in the main stack."""
    return {"Fn::ImportValue": sub(f"${{{names.PARAM_STORAGE_STACK}}}-{output}")}


_RECORDS: Any = _imported(names.OUTPUT_RECORDS_BUCKET)


def _records_arn(suffix: str = "") -> Any:
    return {"Fn::Sub": [f"arn:aws:s3:::${{Bucket}}{suffix}", {"Bucket": _RECORDS}]}


def _vpc(prefix: str, cidr: str) -> dict[str, Any]:
    """A VPC with an internet gateway and one public subnet per availability zone. Hosts get
    public addresses for inbound SSH from the driver; what they may reach is up to their
    security groups."""
    vpc = f"{prefix}Vpc"
    resources: dict[str, Any] = {
        vpc: {
            "Type": "AWS::EC2::VPC",
            "Properties": {
                "CidrBlock": cidr,
                "EnableDnsSupport": True,
                "EnableDnsHostnames": True,
                "Tags": _name_tag(prefix.lower()),
            },
        },
        f"{prefix}InternetGateway": {
            "Type": "AWS::EC2::InternetGateway",
            "Properties": {"Tags": _name_tag(prefix.lower())},
        },
        f"{prefix}GatewayAttachment": {
            "Type": "AWS::EC2::VPCGatewayAttachment",
            "Properties": {"VpcId": ref(vpc), "InternetGatewayId": ref(f"{prefix}InternetGateway")},
        },
        f"{prefix}RouteTable": {
            "Type": "AWS::EC2::RouteTable",
            "Properties": {"VpcId": ref(vpc), "Tags": _name_tag(prefix.lower())},
        },
        f"{prefix}DefaultRoute": {
            "Type": "AWS::EC2::Route",
            "DependsOn": f"{prefix}GatewayAttachment",
            "Properties": {
                "RouteTableId": ref(f"{prefix}RouteTable"),
                "DestinationCidrBlock": "0.0.0.0/0",
                "GatewayId": ref(f"{prefix}InternetGateway"),
            },
        },
    }
    for index in range(names.AVAILABILITY_ZONES):
        subnet = f"{prefix}Subnet{index}"
        resources[subnet] = {
            "Type": "AWS::EC2::Subnet",
            "Properties": {
                "VpcId": ref(vpc),
                "AvailabilityZone": {"Fn::Select": [index, {"Fn::GetAZs": ""}]},
                "CidrBlock": {"Fn::Select": [index, {"Fn::Cidr": [cidr, 4, 12]}]},
                "MapPublicIpOnLaunch": True,
                "Tags": _name_tag(f"{prefix.lower()}-{index}"),
            },
        }
        resources[f"{subnet}RouteTable"] = {
            "Type": "AWS::EC2::SubnetRouteTableAssociation",
            "Properties": {"SubnetId": ref(subnet), "RouteTableId": ref(f"{prefix}RouteTable")},
        }
    return resources


def _subnets(prefix: str) -> list[Any]:
    return [ref(f"{prefix}Subnet{index}") for index in range(names.AVAILABILITY_ZONES)]


def _subnet_arns(prefix: str) -> list[Any]:
    return [
        sub(f"arn:aws:ec2:${{AWS::Region}}:${{AWS::AccountId}}:subnet/${{{prefix}Subnet{index}}}")
        for index in range(names.AVAILABILITY_ZONES)
    ]


def _repositories(prefix: str) -> Any:
    return sub(f"arn:aws:ecr:${{AWS::Region}}:${{AWS::AccountId}}:repository/{prefix}/*")


_PULL_ACTIONS = [
    "ecr:BatchGetImage",
    "ecr:GetDownloadUrlForLayer",
    "ecr:BatchCheckLayerAvailability",
]
_PUSH_ACTIONS = [
    "ecr:BatchCheckLayerAvailability",
    "ecr:InitiateLayerUpload",
    "ecr:UploadLayerPart",
    "ecr:CompleteLayerUpload",
    "ecr:PutImage",
]

_ROLES = {
    "PullRole": (
        _PULL_ACTIONS,
        [names.ARTIFACT_REPOSITORY_PREFIX, names.CHECKPOINT_REPOSITORY_PREFIX],
    ),
    "BuildPushRole": (sorted({*_PUSH_ACTIONS, *_PULL_ACTIONS}), [names.ARTIFACT_REPOSITORY_PREFIX]),
    "CheckpointPushRole": (
        sorted({*_PUSH_ACTIONS, *_PULL_ACTIONS}),
        [names.CHECKPOINT_REPOSITORY_PREFIX],
    ),
}


def _registry_roles() -> dict[str, Any]:
    """Roles a driver assumes to mint narrowly scoped registry tokens; each session's policy
    narrows them further, to one repository."""
    resources: dict[str, Any] = {}
    for role, (actions, prefixes) in _ROLES.items():
        resources[role] = {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "AssumeRolePolicyDocument": _policy(
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": sub("arn:aws:iam::${AWS::AccountId}:root")},
                        "Action": "sts:AssumeRole",
                    }
                ),
                "MaxSessionDuration": 3600,
                "Policies": [
                    {
                        "PolicyName": "registry",
                        "PolicyDocument": _policy(
                            {
                                "Effect": "Allow",
                                "Action": "ecr:GetAuthorizationToken",
                                "Resource": "*",
                            },
                            {
                                "Effect": "Allow",
                                "Action": actions,
                                "Resource": [_repositories(prefix) for prefix in prefixes],
                            },
                        ),
                    }
                ],
            },
        }
    return resources


def _runtime_network() -> dict[str, Any]:
    """What confines the runtime VPC: S3 reachable only for ECR's layer bucket, the registry API
    through private endpoints (switched by `EcrEndpoints`), and DNS answering only the names
    those need."""
    resources: dict[str, Any] = {
        "S3GatewayEndpoint": {
            "Type": "AWS::EC2::VPCEndpoint",
            "Properties": {
                "VpcId": ref("RuntimeVpc"),
                "ServiceName": sub("com.amazonaws.${AWS::Region}.s3"),
                "VpcEndpointType": "Gateway",
                "RouteTableIds": [ref("RuntimeRouteTable")],
                "PolicyDocument": _policy(
                    {
                        "Effect": "Allow",
                        "Principal": "*",
                        "Action": "s3:GetObject",
                        "Resource": sub("arn:aws:s3:::prod-${AWS::Region}-starport-layer-bucket/*"),
                    }
                ),
            },
        },
        "EndpointSecurityGroup": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupDescription": "ECR interface endpoints, reachable from the runtime VPC",
                "VpcId": ref("RuntimeVpc"),
                "SecurityGroupIngress": [
                    {
                        "IpProtocol": "tcp",
                        "FromPort": 443,
                        "ToPort": 443,
                        "CidrIp": names.RUNTIME_VPC_CIDR,
                    }
                ],
                "Tags": _name_tag("ecr-endpoints"),
            },
        },
    }
    role_arn = {role: get_att(role, "Arn") for role in _ROLES}
    endpoint_policy = _policy(
        {
            "Effect": "Allow",
            "Principal": "*",
            "Action": "ecr:GetAuthorizationToken",
            "Resource": "*",
            "Condition": {
                "ArnEquals": {
                    "aws:PrincipalArn": [role_arn["PullRole"], role_arn["CheckpointPushRole"]]
                }
            },
        },
        {
            "Effect": "Allow",
            "Principal": "*",
            "Action": _PULL_ACTIONS,
            "Resource": [
                _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
                _repositories(names.CHECKPOINT_REPOSITORY_PREFIX),
            ],
            "Condition": {
                "ArnEquals": {
                    "aws:PrincipalArn": [role_arn["PullRole"], role_arn["CheckpointPushRole"]]
                }
            },
        },
        {
            "Effect": "Allow",
            "Principal": "*",
            "Action": _PUSH_ACTIONS,
            "Resource": _repositories(names.CHECKPOINT_REPOSITORY_PREFIX),
            "Condition": {"ArnEquals": {"aws:PrincipalArn": role_arn["CheckpointPushRole"]}},
        },
    )
    for name, service in (("EcrApiEndpoint", "ecr.api"), ("EcrDkrEndpoint", "ecr.dkr")):
        resources[name] = {
            "Type": "AWS::EC2::VPCEndpoint",
            "Condition": "EcrEndpointsOn",
            "Properties": {
                "VpcId": ref("RuntimeVpc"),
                "ServiceName": sub(f"com.amazonaws.${{AWS::Region}}.{service}"),
                "VpcEndpointType": "Interface",
                "PrivateDnsEnabled": True,
                # One zone keeps the hourly cost down; hosts in the other zone reach it across.
                "SubnetIds": [ref("RuntimeSubnet0")],
                "SecurityGroupIds": [ref("EndpointSecurityGroup")],
                "PolicyDocument": endpoint_policy,
            },
        }
    resources.update(
        {
            "AllowedDomains": {
                "Type": "AWS::Route53Resolver::FirewallDomainList",
                "Properties": {
                    "Name": sub("${AWS::StackName}-allowed"),
                    "Domains": [
                        sub("api.ecr.${AWS::Region}.amazonaws.com."),
                        sub("*.dkr.ecr.${AWS::Region}.amazonaws.com."),
                        sub("s3.${AWS::Region}.amazonaws.com."),
                        sub("*.s3.${AWS::Region}.amazonaws.com."),
                        # S3's read endpoint, which bucket names (ECR's layer bucket among them)
                        # are CNAMEs to. Trusting redirections covers a lookup that follows the
                        # CNAME, but a stub resolver that has cached the CNAME and not the
                        # target's (short-lived) addresses asks for this name directly.
                        sub("s3-r-w.${AWS::Region}.amazonaws.com."),
                        # The hosts' own names, which tools like sudo resolve.
                        "*.compute.internal.",
                        "*.ec2.internal.",
                    ],
                },
            },
            "AllDomains": {
                "Type": "AWS::Route53Resolver::FirewallDomainList",
                "Properties": {"Name": sub("${AWS::StackName}-all"), "Domains": ["*."]},
            },
            "DnsFirewallRules": {
                "Type": "AWS::Route53Resolver::FirewallRuleGroup",
                "Properties": {
                    "Name": sub("${AWS::StackName}-runtime"),
                    "FirewallRules": [
                        {
                            "Priority": 100,
                            "Action": "ALLOW",
                            "FirewallDomainListId": ref("AllowedDomains"),
                            # By default each name in a CNAME chain is checked against the rules
                            # too, and S3 names (ECR's layer bucket among them) are CNAMEs to
                            # regional names that vary. Every allowed name is AWS's own, served by
                            # AWS's DNS, so where it redirects is AWS's choice as well.
                            "FirewallDomainRedirectionAction": "TRUST_REDIRECTION_DOMAIN",
                        },
                        {
                            "Priority": 200,
                            "Action": "BLOCK",
                            "BlockResponse": "NXDOMAIN",
                            "FirewallDomainListId": ref("AllDomains"),
                        },
                    ],
                },
            },
            "DnsFirewallAssociation": {
                "Type": "AWS::Route53Resolver::FirewallRuleGroupAssociation",
                "Properties": {
                    "Name": sub("${AWS::StackName}-runtime"),
                    "FirewallRuleGroupId": ref("DnsFirewallRules"),
                    "VpcId": ref("RuntimeVpc"),
                    "Priority": 101,
                    "MutationProtection": "DISABLED",
                },
            },
            "DnsQueryLogs": {
                "Type": "AWS::Logs::LogGroup",
                "Properties": {"RetentionInDays": 30},
            },
            "DnsQueryLogging": {
                "Type": "AWS::Route53Resolver::ResolverQueryLoggingConfig",
                "Properties": {
                    "Name": sub("${AWS::StackName}-runtime"),
                    "DestinationArn": get_att("DnsQueryLogs", "Arn"),
                },
            },
            "DnsQueryLoggingAssociation": {
                "Type": "AWS::Route53Resolver::ResolverQueryLoggingConfigAssociation",
                "Properties": {
                    "ResolverQueryLogConfigId": ref("DnsQueryLogging"),
                    "ResourceId": ref("RuntimeVpc"),
                },
            },
        }
    )
    return resources


def _runtime_policy() -> dict[str, Any]:
    """What a driver may do, attached to the driver role only. Launching is limited to the
    stack's subnets, with the managed and stack tags applied at creation, IMDSv2 required and no
    instance profile (no `iam:PassRole` is granted); everything else acts only on resources
    carrying this stack's tag. With `Maintenance=true`, an explicit deny on every write overrides
    all of it; since only the driver role carries it, the identity running setup is unaffected."""
    stack_tag = {f"aws:ResourceTag/{names.TAG_STACK}": ref("AWS::StackName")}
    region_account = "arn:aws:ec2:${AWS::Region}:${AWS::AccountId}"
    statements: list[Any] = [
        {"Sid": "Describe", "Effect": "Allow", "Action": "ec2:Describe*", "Resource": "*"},
        {
            "Sid": "LaunchTaggedInstances",
            "Effect": "Allow",
            "Action": "ec2:RunInstances",
            "Resource": [
                sub(f"{region_account}:instance/*"),
                sub(f"{region_account}:volume/*"),
                sub(f"{region_account}:network-interface/*"),
            ],
            "Condition": {
                "StringEquals": {
                    f"aws:RequestTag/{names.TAG_MANAGED}": "true",
                    f"aws:RequestTag/{names.TAG_STACK}": ref("AWS::StackName"),
                }
            },
        },
        {
            "Sid": "LaunchWithMetadataLockedDown",
            "Effect": "Deny",
            "Action": "ec2:RunInstances",
            "Resource": sub(f"{region_account}:instance/*"),
            "Condition": {"StringNotEquals": {"ec2:MetadataHttpTokens": "required"}},
        },
        {
            "Sid": "LaunchIntoStackSubnets",
            "Effect": "Allow",
            "Action": "ec2:RunInstances",
            "Resource": [*_subnet_arns("Runtime"), *_subnet_arns("Build")],
        },
        {
            "Sid": "LaunchWithStackSecurityGroups",
            "Effect": "Allow",
            "Action": "ec2:RunInstances",
            "Resource": sub(f"{region_account}:security-group/*"),
            "Condition": {"StringEquals": stack_tag},
        },
        {
            "Sid": "LaunchFromImages",
            "Effect": "Allow",
            "Action": "ec2:RunInstances",
            "Resource": sub("arn:aws:ec2:${AWS::Region}::image/*"),
        },
        {
            "Sid": "TagOnCreation",
            "Effect": "Allow",
            "Action": "ec2:CreateTags",
            "Resource": "*",
            "Condition": {
                "StringEquals": {"ec2:CreateAction": ["RunInstances", "CreateSecurityGroup"]}
            },
        },
        {
            "Sid": "CreateSecurityGroupsInStackVpcs",
            "Effect": "Allow",
            "Action": "ec2:CreateSecurityGroup",
            "Resource": [
                sub(f"{region_account}:vpc/${{RuntimeVpc}}"),
                sub(f"{region_account}:vpc/${{BuildVpc}}"),
            ],
        },
        {
            "Sid": "CreateTaggedSecurityGroups",
            "Effect": "Allow",
            "Action": "ec2:CreateSecurityGroup",
            "Resource": sub(f"{region_account}:security-group/*"),
            "Condition": {
                "StringEquals": {
                    f"aws:RequestTag/{names.TAG_MANAGED}": "true",
                    f"aws:RequestTag/{names.TAG_STACK}": ref("AWS::StackName"),
                }
            },
        },
        {
            "Sid": "ManageStackSecurityGroups",
            "Effect": "Allow",
            "Action": [
                "ec2:AuthorizeSecurityGroupIngress",
                "ec2:AuthorizeSecurityGroupEgress",
                "ec2:RevokeSecurityGroupIngress",
                "ec2:RevokeSecurityGroupEgress",
                "ec2:DeleteSecurityGroup",
            ],
            "Resource": sub(f"{region_account}:security-group/*"),
            "Condition": {"StringEquals": stack_tag},
        },
        {
            "Sid": "ManageStackInstances",
            "Effect": "Allow",
            "Action": [
                "ec2:TerminateInstances",
                "ec2:ModifyInstanceMetadataOptions",
                "ec2:GetConsoleOutput",
            ],
            "Resource": sub(f"{region_account}:instance/*"),
            "Condition": {"StringEquals": stack_tag},
        },
        {
            "Sid": "AssumeRegistryRoles",
            "Effect": "Allow",
            "Action": "sts:AssumeRole",
            "Resource": [get_att(role, "Arn") for role in _ROLES],
        },
        {
            "Sid": "Records",
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
            "Resource": _records_arn("/*"),
        },
        {
            "Sid": "ListRecords",
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": _records_arn(),
        },
        {
            "Sid": "ReadStack",
            "Effect": "Allow",
            "Action": ["cloudformation:DescribeStacks", "ssm:GetParameter"],
            "Resource": [
                ref("AWS::StackId"),
                sub("arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:parameter${JanitorHeartbeat}"),
            ],
        },
        {
            # Artifact repositories, created by the driver as trusted code (one per artifact),
            # tagged at creation so they are this installation's from the start.
            "Sid": "CreateArtifactRepositories",
            "Effect": "Allow",
            "Action": ["ecr:CreateRepository", "ecr:TagResource"],
            "Resource": _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
            "Condition": {
                "StringEquals": {f"aws:RequestTag/{names.TAG_STACK}": ref("AWS::StackName")}
            },
        },
        {
            # Reads over the installation's artifact repositories, scoped by the ARN prefix. Not
            # gated on the stack resource tag: a resource-tag condition on these read actions
            # denies a describe of a repository the driver itself just created (the same reason
            # ec2:Describe* above is ungated), which fails the image_build stage.
            "Sid": "ReadArtifactRepositories",
            "Effect": "Allow",
            "Action": [
                "ecr:GetRepositoryPolicy",
                "ecr:DescribeRepositories",
                "ecr:DescribeImages",
                "ecr:ListImages",
            ],
            "Resource": _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
        },
        {
            "Sid": "ManageArtifactRepositories",
            "Effect": "Allow",
            "Action": "ecr:SetRepositoryPolicy",
            "Resource": _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
            "Condition": {"StringEquals": stack_tag},
        },
        {
            "Sid": "ReadQuotas",
            "Effect": "Allow",
            "Action": "servicequotas:GetServiceQuota",
            "Resource": "*",
        },
        _if(
            "MaintenanceOn",
            {
                "Sid": "MaintenanceWindow",
                "Effect": "Deny",
                "Action": [
                    "ec2:RunInstances",
                    "ec2:CreateSecurityGroup",
                    "ec2:CreateTags",
                    "ec2:AuthorizeSecurityGroupIngress",
                    "ec2:AuthorizeSecurityGroupEgress",
                    "ec2:ModifyInstanceMetadataOptions",
                    "s3:PutObject",
                    "s3:DeleteObject",
                    "sts:AssumeRole",
                    "ecr:CreateRepository",
                    "ecr:SetRepositoryPolicy",
                ],
                "Resource": "*",
            },
        ),
    ]
    return {
        "Type": "AWS::IAM::ManagedPolicy",
        "Properties": {
            "Description": sub("What a behaviors-ec2 driver may do in stack ${AWS::StackName}"),
            "PolicyDocument": _policy(*statements),
        },
    }


def _driver_role() -> dict[str, Any]:
    """The identity drivers run as, kept separate from whoever installs and maintains the stack.
    Any principal in the account allowed to assume it may; during maintenance its trust policy
    also refuses new sessions."""
    return {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "Description": sub("Drivers of behaviors-ec2 stack ${AWS::StackName}"),
            "AssumeRolePolicyDocument": _policy(
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": sub("arn:aws:iam::${AWS::AccountId}:root")},
                    "Action": "sts:AssumeRole",
                },
                _if(
                    "MaintenanceOn",
                    {
                        "Effect": "Deny",
                        "Principal": {"AWS": "*"},
                        "Action": "sts:AssumeRole",
                    },
                ),
            ),
            # One hour: a removed machine's driver-role sessions end within it. Refresh makes the
            # shorter sessions invisible to drivers.
            "MaxSessionDuration": 3600,
            "ManagedPolicyArns": [ref("RuntimePolicy")],
        },
    }


# The installation's ID: its storage stack's own, so it outlives the main stack.
_INSTALLATION_ID: Any = _imported(names.OUTPUT_INSTALLATION_ID)


def _janitor() -> dict[str, Any]:
    region_account = "arn:aws:ec2:${AWS::Region}:${AWS::AccountId}"
    stack_tag = {f"aws:ResourceTag/{names.TAG_STACK}": ref("AWS::StackName")}
    alarm_actions = _if("HasAlarmEmail", [ref("AlarmTopic")])
    installation_tag = {f"aws:ResourceTag/{names.TAG_INSTALLATION}": _INSTALLATION_ID}
    image_resources = [
        sub("arn:aws:ec2:${AWS::Region}::image/*"),
        sub("arn:aws:ec2:${AWS::Region}::snapshot/*"),
    ]
    return {
        "JanitorHeartbeat": {
            "Type": "AWS::SSM::Parameter",
            "Properties": {
                "Name": sub("/${AWS::StackName}/janitor-heartbeat"),
                "Type": "String",
                "Value": "never",
                "Description": "When the janitor last completed a pass (ISO 8601)",
            },
        },
        "JanitorRole": {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "AssumeRolePolicyDocument": _policy(
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "lambda.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ),
                "ManagedPolicyArns": [
                    "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
                ],
                "Policies": [
                    {
                        "PolicyName": "janitor",
                        "PolicyDocument": _policy(
                            {
                                "Effect": "Allow",
                                "Action": [
                                    "ec2:DescribeInstances",
                                    "ec2:DescribeSecurityGroups",
                                    "ec2:DescribeImages",
                                    "ec2:DescribeSnapshots",
                                ],
                                "Resource": "*",
                            },
                            {
                                "Effect": "Allow",
                                "Action": ["ec2:DeregisterImage", "ec2:DeleteSnapshot"],
                                "Resource": image_resources,
                                "Condition": {"StringEquals": installation_tag},
                            },
                            {
                                # Retention: giving up ownership, and only that.
                                "Effect": "Allow",
                                "Action": "ec2:DeleteTags",
                                "Resource": image_resources,
                                "Condition": {
                                    "StringEquals": installation_tag,
                                    "ForAllValues:StringEquals": {
                                        "aws:TagKeys": list(names.OWNERSHIP_TAGS)
                                    },
                                },
                            },
                            {
                                "Effect": "Allow",
                                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                                "Resource": [
                                    _records_arn(f"/{names.IMAGE_RECORDS_PREFIX}*"),
                                    _records_arn(f"/{names.ARTIFACT_RECORDS_PREFIX}*"),
                                    _records_arn(f"/{names.PIN_RECORDS_PREFIX}*"),
                                ],
                            },
                            {
                                # The advisory reclamation report.
                                "Effect": "Allow",
                                "Action": "s3:PutObject",
                                "Resource": _records_arn(f"/{names.RECLAMATION_REPORT_KEY}"),
                            },
                            {
                                # Image sizes for the report; reads only.
                                "Effect": "Allow",
                                "Action": "ecr:DescribeImages",
                                "Resource": _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
                            },
                            {
                                # Reclamation: an artifact's repository, once its record is
                                # `reclaiming` (see the janitor's `reclaim_artifacts`).
                                "Effect": "Allow",
                                "Action": "ecr:DeleteRepository",
                                "Resource": _repositories(names.ARTIFACT_REPOSITORY_PREFIX),
                                "Condition": {"StringEquals": stack_tag},
                            },
                            {
                                "Effect": "Allow",
                                "Action": "s3:ListBucket",
                                "Resource": _records_arn(),
                                "Condition": {
                                    "StringLike": {
                                        "s3:prefix": [
                                            f"{names.IMAGE_RECORDS_PREFIX}*",
                                            f"{names.ARTIFACT_RECORDS_PREFIX}*",
                                            f"{names.PIN_RECORDS_PREFIX}*",
                                        ]
                                    }
                                },
                            },
                            {
                                "Effect": "Allow",
                                "Action": "ec2:TerminateInstances",
                                "Resource": sub(f"{region_account}:instance/*"),
                                "Condition": {"StringEquals": stack_tag},
                            },
                            {
                                "Effect": "Allow",
                                "Action": "ec2:DeleteSecurityGroup",
                                "Resource": sub(f"{region_account}:security-group/*"),
                                "Condition": {"StringEquals": stack_tag},
                            },
                            {
                                "Effect": "Allow",
                                "Action": "sqs:SendMessage",
                                "Resource": get_att("JanitorDeadLetters", "Arn"),
                            },
                            {
                                "Effect": "Allow",
                                "Action": "ssm:PutParameter",
                                "Resource": sub(
                                    "arn:aws:ssm:${AWS::Region}:${AWS::AccountId}:"
                                    "parameter${JanitorHeartbeat}"
                                ),
                            },
                        ),
                    }
                ],
            },
        },
        "JanitorLogs": {
            "Type": "AWS::Logs::LogGroup",
            "Properties": {
                "LogGroupName": sub("/behaviors/${AWS::StackName}/janitor"),
                "RetentionInDays": 30,
            },
        },
        "JanitorFunction": {
            "Type": "AWS::Lambda::Function",
            "Properties": {
                "Description": (
                    "Terminates expired leases; deletes orphaned groups; reclaims image drafts"
                ),
                "Runtime": "python3.12",
                "Handler": names.JANITOR_HANDLER,
                "Code": {
                    "S3Bucket": _imported(names.OUTPUT_DEPLOYMENT_BUCKET),
                    "S3Key": ref(names.PARAM_JANITOR_KEY),
                },
                "Role": get_att("JanitorRole", "Arn"),
                # Declared, so it exists before the first run and goes with the stack (Lambda's
                # default group would be created on first use and outlive it).
                "LoggingConfig": {"LogGroup": ref("JanitorLogs")},
                "Timeout": 120,
                "MemorySize": 256,
                "Environment": {
                    "Variables": {
                        "STACK_NAME": ref("AWS::StackName"),
                        "TAG_MANAGED": names.TAG_MANAGED,
                        "TAG_STACK": names.TAG_STACK,
                        "TAG_LEASE": names.TAG_LEASE,
                        "TAG_EXPIRES_AT": names.TAG_EXPIRES_AT,
                        "TAG_CREATED_AT": names.TAG_CREATED_AT,
                        "TAG_BAKE": names.TAG_BAKE,
                        "TAG_INSTALLATION": names.TAG_INSTALLATION,
                        "OWNERSHIP_TAGS": ",".join(names.OWNERSHIP_TAGS),
                        "INSTALLATION_ID": _INSTALLATION_ID,
                        "RECORDS_BUCKET": _RECORDS,
                        "IMAGE_RECORDS_PREFIX": names.IMAGE_RECORDS_PREFIX,
                        "ARTIFACT_RECORDS_PREFIX": names.ARTIFACT_RECORDS_PREFIX,
                        "PIN_RECORDS_PREFIX": names.PIN_RECORDS_PREFIX,
                        "RECLAMATION_REPORT_KEY": names.RECLAMATION_REPORT_KEY,
                        "CACHE_TTL_DAYS": str(names.CACHE_TTL_DAYS),
                        "RECLAIM_ARTIFACTS": "true",
                        "PIN_GRACE_DAYS": str(names.PIN_GRACE_DAYS),
                        "PIN_SKEW_MINUTES": str(names.PIN_SKEW_MINUTES),
                        "METRICS_NAMESPACE": names.METRICS_NAMESPACE,
                        "RECLAIMED_REVISIT_HOURS": str(names.RECLAIMED_REVISIT_HOURS),
                        "HEARTBEAT_PARAMETER": ref("JanitorHeartbeat"),
                        "ORPHAN_GRACE_MINUTES": str(names.ORPHAN_GRACE_MINUTES),
                        "RECLAMATION": ref(names.PARAM_RECLAMATION),
                    }
                },
            },
        },
        # Scheduler's retry policy and dead-letter queue cover delivering the invocation; once
        # Lambda accepts it, a failed execution is Lambda's to retry and record, here.
        "JanitorFailures": {
            "Type": "AWS::Lambda::EventInvokeConfig",
            "Properties": {
                "FunctionName": ref("JanitorFunction"),
                "Qualifier": "$LATEST",
                "MaximumRetryAttempts": 1,
                "MaximumEventAgeInSeconds": 600,
                "DestinationConfig": {
                    "OnFailure": {"Destination": get_att("JanitorDeadLetters", "Arn")}
                },
            },
        },
        "JanitorDeadLetters": {
            "Type": "AWS::SQS::Queue",
            "Properties": {"MessageRetentionPeriod": 1209600, "SqsManagedSseEnabled": True},
        },
        "SchedulerRole": {
            "Type": "AWS::IAM::Role",
            "Properties": {
                "AssumeRolePolicyDocument": _policy(
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "scheduler.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                        "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}},
                    }
                ),
                "Policies": [
                    {
                        "PolicyName": "invoke-janitor",
                        "PolicyDocument": _policy(
                            {
                                "Effect": "Allow",
                                "Action": "lambda:InvokeFunction",
                                "Resource": get_att("JanitorFunction", "Arn"),
                            },
                            {
                                "Effect": "Allow",
                                "Action": "sqs:SendMessage",
                                "Resource": get_att("JanitorDeadLetters", "Arn"),
                            },
                        ),
                    }
                ],
            },
        },
        "JanitorSchedule": {
            "Type": "AWS::Scheduler::Schedule",
            "Properties": {
                "Description": "Runs the behaviors-ec2 janitor",
                "ScheduleExpression": f"rate({names.JANITOR_RATE_MINUTES} minutes)",
                "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": {
                    "Arn": get_att("JanitorFunction", "Arn"),
                    "RoleArn": get_att("SchedulerRole", "Arn"),
                    "RetryPolicy": {"MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 300},
                    "DeadLetterConfig": {"Arn": get_att("JanitorDeadLetters", "Arn")},
                },
            },
        },
        "AlarmTopic": {
            "Type": "AWS::SNS::Topic",
            "Condition": "HasAlarmEmail",
            "Properties": {
                "Subscription": [{"Protocol": "email", "Endpoint": ref(names.PARAM_ALARM_EMAIL)}]
            },
        },
        "JanitorDeadLetterAlarm": {
            "Type": "AWS::CloudWatch::Alarm",
            "Properties": {
                "AlarmDescription": "A janitor invocation failed after its retries",
                "Namespace": "AWS/SQS",
                "MetricName": "ApproximateNumberOfMessagesVisible",
                "Dimensions": [
                    {"Name": "QueueName", "Value": get_att("JanitorDeadLetters", "QueueName")}
                ],
                "Statistic": "Maximum",
                "Period": 300,
                "EvaluationPeriods": 1,
                "Threshold": 0,
                "ComparisonOperator": "GreaterThanThreshold",
                "TreatMissingData": "notBreaching",
                "AlarmActions": alarm_actions,
            },
        },
        "JanitorErrorAlarm": {
            "Type": "AWS::CloudWatch::Alarm",
            "Properties": {
                "AlarmDescription": "The janitor raised an error",
                "Namespace": "AWS/Lambda",
                "MetricName": "Errors",
                "Dimensions": [{"Name": "FunctionName", "Value": ref("JanitorFunction")}],
                "Statistic": "Sum",
                "Period": 900,
                "EvaluationPeriods": 1,
                "Threshold": 0,
                "ComparisonOperator": "GreaterThanThreshold",
                "TreatMissingData": "notBreaching",
                "AlarmActions": alarm_actions,
            },
        },
        "JanitorStalledAlarm": {
            "Type": "AWS::CloudWatch::Alarm",
            "Properties": {
                "AlarmDescription": (
                    "Some janitor maintenance phase (not necessarily the same one) was incomplete "
                    "in each of the last three 5-minute periods: maintenance is falling behind. "
                    "The MaintenancePhaseIncomplete metric and the janitor's logs name the phase"
                ),
                "Namespace": names.METRICS_NAMESPACE,
                "MetricName": names.METRIC_INCOMPLETE_PHASES,
                "Dimensions": [{"Name": "Stack", "Value": ref("AWS::StackName")}],
                "Statistic": "Maximum",
                "Period": 300,
                "EvaluationPeriods": 3,
                "DatapointsToAlarm": 3,
                "Threshold": 0,
                "ComparisonOperator": "GreaterThanThreshold",
                # A janitor that doesn't run at all is the silent alarm's to report.
                "TreatMissingData": "notBreaching",
                "AlarmActions": alarm_actions,
            },
        },
        "JanitorSilentAlarm": {
            "Type": "AWS::CloudWatch::Alarm",
            "Properties": {
                "AlarmDescription": "The janitor has not run for 15 minutes",
                "Namespace": "AWS/Lambda",
                "MetricName": "Invocations",
                "Dimensions": [{"Name": "FunctionName", "Value": ref("JanitorFunction")}],
                "Statistic": "Sum",
                "Period": 900,
                "EvaluationPeriods": 1,
                "Threshold": 1,
                "ComparisonOperator": "LessThanThreshold",
                "TreatMissingData": "breaching",
                "AlarmActions": alarm_actions,
            },
        },
    }


def main_template() -> Template:
    """The main stack."""
    resources: dict[str, Any] = {
        **_vpc("Runtime", names.RUNTIME_VPC_CIDR),
        **_vpc("Build", names.BUILD_VPC_CIDR),
        **_registry_roles(),
        **_runtime_network(),
        "RuntimePolicy": _runtime_policy(),
        "DriverRole": _driver_role(),
        **_janitor(),
    }
    outputs: dict[str, Any] = {
        names.OUTPUT_TEMPLATE_VERSION: {"Value": ".".join(map(str, names.TEMPLATE_VERSION))},
        names.OUTPUT_RUNTIME_VPC: {"Value": ref("RuntimeVpc")},
        names.OUTPUT_BUILD_VPC: {"Value": ref("BuildVpc")},
        names.OUTPUT_RUNTIME_SUBNETS: {"Value": {"Fn::Join": [",", _subnets("Runtime")]}},
        names.OUTPUT_BUILD_SUBNETS: {"Value": {"Fn::Join": [",", _subnets("Build")]}},
        names.OUTPUT_ENDPOINT_SECURITY_GROUP: {"Value": ref("EndpointSecurityGroup")},
        names.OUTPUT_RECORDS_BUCKET: {"Value": _RECORDS},
        names.OUTPUT_RUNTIME_POLICY: {"Value": ref("RuntimePolicy")},
        names.OUTPUT_DRIVER_ROLE: {"Value": get_att("DriverRole", "Arn")},
        names.OUTPUT_PULL_ROLE: {"Value": get_att("PullRole", "Arn")},
        names.OUTPUT_BUILD_PUSH_ROLE: {"Value": get_att("BuildPushRole", "Arn")},
        names.OUTPUT_CHECKPOINT_PUSH_ROLE: {"Value": get_att("CheckpointPushRole", "Arn")},
        names.OUTPUT_HEARTBEAT_PARAMETER: {"Value": ref("JanitorHeartbeat")},
        names.OUTPUT_INSTALLATION_ID: {"Value": _INSTALLATION_ID},
        names.PARAM_MAINTENANCE_NOTE: {
            "Description": "Who began the current maintenance, when, and why",
            "Value": {
                "Fn::If": ["MaintenanceOn", ref(names.PARAM_MAINTENANCE_NOTE), "not in maintenance"]
            },
        },
    }
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "behaviors-ec2: networks, registry access and cleanup for EC2 host leases",
        # W6001: the records bucket and installation ID are re-exposed among this stack's outputs
        # on purpose, so drivers (whose role may describe only this stack) find them here.
        "Metadata": {"cfn-lint": {"config": {"ignore_checks": ["W6001"]}}},
        "Parameters": {
            names.PARAM_STORAGE_STACK: {"Type": "String"},
            names.PARAM_JANITOR_KEY: {"Type": "String"},
            names.PARAM_ECR_ENDPOINTS: {
                "Type": "String",
                "AllowedValues": ["on", "off"],
                "Default": "off",
            },
            names.PARAM_MAINTENANCE: {
                "Type": "String",
                "AllowedValues": ["true", "false"],
                "Default": "false",
            },
            names.PARAM_MAINTENANCE_NOTE: {"Type": "String", "Default": ""},
            names.PARAM_RECLAMATION: {
                "Type": "String",
                "AllowedValues": ["report", "delete"],
                "Default": "report",
            },
            names.PARAM_ALARM_EMAIL: {"Type": "String", "Default": ""},
        },
        "Conditions": {
            "EcrEndpointsOn": {"Fn::Equals": [ref(names.PARAM_ECR_ENDPOINTS), "on"]},
            "MaintenanceOn": {"Fn::Equals": [ref(names.PARAM_MAINTENANCE), "true"]},
            "HasAlarmEmail": {"Fn::Not": [{"Fn::Equals": [ref(names.PARAM_ALARM_EMAIL), ""]}]},
        },
        "Resources": resources,
        "Outputs": outputs,
    }


def render(template: Template) -> str:
    return json.dumps(template, indent=1, sort_keys=True)
