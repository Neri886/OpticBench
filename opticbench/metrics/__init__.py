"""Extensible Metric Plugin Architecture for OpticBench."""

from .base import (
    CustomMetricRecipe,
    MetricContext,
    MetricPackMeta,
    MetricPlugin,
    MetricResult,
    MetricSpec,
)
from .registry import MetricRegistry, get_default_registry
from .rules import export_metric_rules_python, get_metric_rule, list_metric_rules

__all__ = [
    "CustomMetricRecipe",
    "MetricContext",
    "MetricPackMeta",
    "MetricPlugin",
    "MetricResult",
    "MetricSpec",
    "MetricRegistry",
    "get_default_registry",
    "get_metric_rule",
    "list_metric_rules",
    "export_metric_rules_python",
]
