"""MetaTables trace handle; SDK owns tracer-provider configuration."""

from opentelemetry import trace

tracer = trace.get_tracer("metatables")
