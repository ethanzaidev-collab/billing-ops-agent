"""A billing ticket agent on LangGraph: code decides about money, people approve, crashes do not repeat a refund."""

import os

# LangChain sends every prompt to LangSmith if these are set, and they may be set for some other project on this machine.
# Tickets are customer data, so tracing stays off here whatever the environment says.
for _name in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2"):
    os.environ[_name] = "false"
