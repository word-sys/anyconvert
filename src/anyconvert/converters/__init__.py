"""Universal bidirectional converter registry and format pipelines."""

from __future__ import annotations

from anyconvert.converters.dispatcher import (
    FORMAT_ALIASES,
    ConversionOptions,
    ConverterRegistry,
    ConverterRoute,
    DirectConverter,
    SourceInput,
    SourceReader,
    TargetEmitterFactory,
    build_default_registry,
    detect_source_format,
    get_default_registry,
    normalize_format,
    reset_default_registry,
)

__all__ = [
    "FORMAT_ALIASES",
    "SourceInput",
    "ConversionOptions",
    "SourceReader",
    "TargetEmitterFactory",
    "DirectConverter",
    "ConverterRoute",
    "ConverterRegistry",
    "normalize_format",
    "detect_source_format",
    "build_default_registry",
    "get_default_registry",
    "reset_default_registry",
]
