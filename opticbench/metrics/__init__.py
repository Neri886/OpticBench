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

__all__ = [
    "CustomMetricRecipe",
    "MetricContext",
    "MetricPackMeta",
    "MetricPlugin",
    "MetricResult",
    "MetricSpec",
    "MetricRegistry",
    "get_default_registry",
]
