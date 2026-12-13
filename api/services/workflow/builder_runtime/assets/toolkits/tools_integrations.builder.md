## Giving the agent a tool

A node can only use the tools listed in its `tool_uuids`. For startCall and
agentNode, `tool_uuids` is an array of tool UUID strings. A tool does nothing
unless a node both lists it and the node's prompt tells the agent when to call
it, so add the binding and its calling instructions in the same edit. Keep
existing bindings the request does not affect. Read `get_node_type` only for
fields or node types the SDK reference does not cover.

When the requested change needs a tool that does not exist, create it first
and put the returned `tool_uuid` in the node's `tool_uuids`. List an unknown
endpoint as a configuration gap.

Check the affected tool, node prompt and inherited global rules together. Keep
their trigger conditions consistent and preserve unrelated prompt wording,
nodes and branches. The agent should call a tool only when its stated trigger
is met, and should not claim success before the result. A tool's configured
announcement supplies its own speech; do not repeat it in the node prompt.
