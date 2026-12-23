"""Checked before a request runs: options that are not simulated, and options with a fixed list of values."""
from __future__ import annotations

# An option here changes what a function does or what Lambda answers. Ignoring one would make a test pass that fails on
# Lambda. An empty value (no dead-letter target, no subnets) asks for nothing and is let through.
FUNCTION = ("DeadLetterConfig", "FileSystemConfigs", "ImageConfig", "KMSKeyArn", "VpcConfig", "RuntimeConfig",
            "CapacityProviderConfig", "DurableConfig", "TenancyConfig", "AcceleratorConfig")
NOT_SIMULATED = {
    "CreateFunction": (*FUNCTION, "CodeSigningConfigArn", "PublishTo"),
    "UpdateFunctionConfiguration": FUNCTION,
    "UpdateFunctionCode": ("SourceKMSKeyArn", "S3ObjectStorageMode", "PublishTo"),
    "PublishVersion": ("PublishTo",),
    "Invoke": ("TenantId", "DurableExecutionName"),
    "InvokeWithResponseStream": ("TenantId",),
    "AddPermission": ("EventSourceToken", "InvokedViaFunctionUrl"),
    "ListFunctions": ("MasterRegion",),
    "CreateEventSourceMapping": (
        "FilterCriteria", "KMSKeyArn", "MetricsConfig", "LoggingConfig", "ScalingConfig", "ParallelizationFactor",
        "StartingPositionTimestamp", "DestinationConfig", "MaximumRecordAgeInSeconds", "BisectBatchOnFunctionError",
        "MaximumRetryAttempts", "Tags", "TumblingWindowInSeconds", "Topics", "Queues", "SourceAccessConfigurations",
        "SelfManagedEventSource", "AmazonManagedKafkaEventSourceConfig", "SelfManagedKafkaEventSourceConfig",
        "DocumentDBEventSourceConfig", "ProvisionedPollerConfig"),
}

ARCHITECTURES = ("x86_64", "arm64")
ENUMS = {
    "InvocationType": ("Event", "RequestResponse", "DryRun"), "LogType": ("None", "Tail"),
    "FunctionUrlAuthType": ("NONE", "AWS_IAM"), "CompatibleArchitecture": ARCHITECTURES,
    "LoggingConfig.LogFormat": ("JSON", "Text"), "TracingConfig.Mode": ("Active", "PassThrough"),
    "LoggingConfig.ApplicationLogLevel": ("TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"),
    "LoggingConfig.SystemLogLevel": ("DEBUG", "INFO", "WARN"), "SnapStart.ApplyOn": ("PublishedVersions", "None"),
}


def _asks(value) -> bool:
    """Whether an option asks for something: a structure or list counts when a part of it does."""
    if isinstance(value, dict):
        return any(_asks(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_asks(v) for v in value)
    return value not in (None, "", False)


def _value(params: dict, path: str):
    for name in path.split("."):
        params = (params or {}).get(name)
    return params


def not_simulated(operation: str, params: dict) -> list:
    found = [name for name in NOT_SIMULATED.get(operation, ()) if _asks(params.get(name))]
    if _value(params, "SnapStart.ApplyOn") == "PublishedVersions":
        found.append("SnapStart")
    if operation == "CreateEventSourceMapping" and params.get("Enabled") is False:
        found.append("Enabled=False")
    return found


def bad_value(operation: str, params: dict):
    """(field as Lambda names it, value, allowed values) of the first option with a value Lambda does not know, or None."""
    # FunctionVersion is an enum of ListFunctions only: elsewhere it is a version number
    enums = {**ENUMS, "FunctionVersion": ("ALL",)} if operation == "ListFunctions" else ENUMS
    for path, allowed in enums.items():
        value = _value(params, path)
        if value is not None and value not in allowed:
            return ".".join(n[0].lower() + n[1:] for n in path.split(".")), value, allowed
    return None
