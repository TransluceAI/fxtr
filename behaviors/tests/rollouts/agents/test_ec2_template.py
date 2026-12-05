"""The stack templates: valid CloudFormation, and the properties the design relies on."""

import ast
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest

# cfn-lint is a development dependency of the repository, not of behaviors: an environment with
# only the package's own dependencies skips these tests.
pytest.importorskip("cfnlint")
from cfnlint.api import ManualArgs, lint  # noqa: E402 - after the skip

from behaviors.rollouts.agents.ec2 import janitor, names, template
from behaviors.rollouts.agents.ec2.packaging import janitor_package


def test_the_templates_are_valid_cloudformation() -> None:
    for built in (template.main_template(), template.storage_template()):
        matches = lint(template.render(built), config=ManualArgs(regions=["us-west-2"]))
        assert matches == [], [str(match) for match in matches]


def _statements(policy_resource: dict[str, Any]) -> list[dict[str, Any]]:
    statements = policy_resource["Properties"]["PolicyDocument"]["Statement"]
    unwrapped: list[dict[str, Any]] = []
    for statement in statements:
        if "Fn::If" in statement:
            statement = statement["Fn::If"][1]  # the statement as it reads with the condition on
        unwrapped.append(statement)
    return unwrapped


def test_runtime_writes_are_confined_to_this_stack() -> None:
    """Every EC2 write the runtime policy allows is limited by the stack's tag, the stack's own
    subnets and VPCs, tags requested at creation, or (for tagging) to the act of creating."""
    resources = template.main_template()["Resources"]
    for statement in _statements(resources["RuntimePolicy"]):
        raw_actions: str | list[str] = statement["Action"]
        actions = raw_actions if isinstance(raw_actions, list) else [raw_actions]
        writes = [a for a in actions if a.startswith("ec2:") and not a.startswith("ec2:Describe")]
        if statement["Effect"] != "Allow" or not writes:
            continue
        resource: Any = statement["Resource"]
        targets: list[Any] = cast(list[Any], resource) if isinstance(resource, list) else []
        confined = (
            "Condition" in statement
            or (targets != [] and all("Fn::Sub" in target for target in targets))
            or statement["Sid"] == "LaunchFromImages"
        )
        assert confined, statement["Sid"]


def test_the_maintenance_deny_covers_launching() -> None:
    resources = template.main_template()["Resources"]
    statements = resources["RuntimePolicy"]["Properties"]["PolicyDocument"]["Statement"]
    (conditional,) = [statement for statement in statements if "Fn::If" in statement]
    condition, deny, otherwise = conditional["Fn::If"]
    assert condition == "MaintenanceOn" and otherwise == {"Ref": "AWS::NoValue"}
    assert deny["Effect"] == "Deny" and "ec2:RunInstances" in deny["Action"]


def test_dns_allows_its_list_before_blocking_everything_else() -> None:
    rules = template.main_template()["Resources"]["DnsFirewallRules"]["Properties"]["FirewallRules"]
    allow = next(rule for rule in rules if rule["Action"] == "ALLOW")
    block = next(rule for rule in rules if rule["Action"] == "BLOCK")
    assert allow["Priority"] < block["Priority"]
    assert allow["FirewallDomainListId"] == {"Ref": "AllowedDomains"}
    # ECR's layer bucket name is a CNAME to a regional S3 name the list doesn't spell out.
    assert allow["FirewallDomainRedirectionAction"] == "TRUST_REDIRECTION_DOMAIN"


def test_dns_allows_the_s3_name_bucket_names_redirect_to() -> None:
    # A resolver that cached the bucket name's CNAME but not its target's addresses asks for the
    # target directly, which redirection trust doesn't cover.
    domains = template.main_template()["Resources"]["AllowedDomains"]["Properties"]["Domains"]
    assert {"Fn::Sub": "s3-r-w.${AWS::Region}.amazonaws.com."} in domains


def test_the_janitor_gets_every_setting_it_reads() -> None:
    variables = template.main_template()["Resources"]["JanitorFunction"]["Properties"][
        "Environment"
    ]["Variables"]
    numbers = {
        "ORPHAN_GRACE_MINUTES",
        "RECLAIMED_REVISIT_HOURS",
        "CACHE_TTL_DAYS",
        "PIN_GRACE_DAYS",
        "PIN_SKEW_MINUTES",
    }
    environment = {name: "1" if name in numbers else "x" for name in variables}
    janitor.Settings.from_environment(environment)  # raises KeyError for anything missing
    # Values rather than settings, but spelled twice.
    assert (
        janitor.PIN_PENDING,
        janitor.PIN_ACTIVE,
        janitor.PIN_ABANDONED,
        janitor.PIN_RELEASED,
    ) == (
        names.PIN_PENDING,
        names.PIN_ACTIVE,
        names.PIN_ABANDONED,
        names.PIN_RELEASED,
    )
    assert (
        janitor.DRAFT,
        janitor.PUBLISHED,
        janitor.RECLAIMING,
        janitor.RECLAIMED,
        janitor.RETAINING,
        janitor.RETAINED,
    ) == (
        names.IMAGE_DRAFT,
        names.IMAGE_PUBLISHED,
        names.IMAGE_RECLAIMING,
        names.IMAGE_RECLAIMED,
        names.IMAGE_RETAINING,
        names.IMAGE_RETAINED,
    )


def test_the_janitor_package_is_reproducible_and_self_contained() -> None:
    first, second = janitor_package(), janitor_package()
    assert first.data == second.data and first.key == f"janitor/{first.sha256}.zip"
    with zipfile.ZipFile(BytesIO(first.data)) as archive:
        assert archive.namelist() == ["janitor.py"]
    assert names.JANITOR_HANDLER == "janitor.handle"
    # Only this module is deployed, so it can import nothing from the package it lives in.
    tree = ast.parse(Path(janitor.__file__).read_text())
    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any(module.startswith("behaviors") for module in imported), imported


def test_failed_janitor_executions_reach_the_dead_letter_queue() -> None:
    resources = template.main_template()["Resources"]
    failures = resources["JanitorFailures"]["Properties"]
    queue = {"Fn::GetAtt": ["JanitorDeadLetters", "Arn"]}
    assert failures["FunctionName"] == {"Ref": "JanitorFunction"}
    assert failures["DestinationConfig"]["OnFailure"]["Destination"] == queue
    (janitor_policy,) = resources["JanitorRole"]["Properties"]["Policies"]
    statements = janitor_policy["PolicyDocument"]["Statement"]
    assert any(s["Action"] == "sqs:SendMessage" and s["Resource"] == queue for s in statements)


def test_only_the_driver_role_carries_the_runtime_policy_and_maintenance_refuses_it() -> None:
    resources = template.main_template()["Resources"]
    carriers = [
        name
        for name, resource in resources.items()
        if {"Ref": "RuntimePolicy"} in resource.get("Properties", {}).get("ManagedPolicyArns", [])
    ]
    assert carriers == ["DriverRole"]
    trust = resources["DriverRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    (conditional,) = [statement for statement in trust if "Fn::If" in statement]
    condition, deny, _ = conditional["Fn::If"]
    assert condition == "MaintenanceOn" and deny["Effect"] == "Deny"


def test_a_starved_maintenance_phase_alarms_after_three_passes() -> None:
    resources = template.main_template()["Resources"]
    alarm = resources["JanitorStalledAlarm"]["Properties"]
    assert alarm["Namespace"] == names.METRICS_NAMESPACE
    assert alarm["MetricName"] == names.METRIC_INCOMPLETE_PHASES == janitor.METRIC_INCOMPLETE_PHASES
    assert (alarm["EvaluationPeriods"], alarm["DatapointsToAlarm"], alarm["Period"]) == (3, 3, 300)
    assert alarm["TreatMissingData"] == "notBreaching"
    assert alarm["AlarmActions"] == resources["JanitorErrorAlarm"]["Properties"]["AlarmActions"]
    variables = resources["JanitorFunction"]["Properties"]["Environment"]["Variables"]
    assert variables["METRICS_NAMESPACE"] == names.METRICS_NAMESPACE
