## Using a document or a recording in the agent

- Put a document's `document_uuid` in a node's `document_uuids`.
- For a node's `greeting_recording_id` or an edge's
  `transition_speech_recording_id`, use the recording's numeric `id` as a
  string (`id: 42` becomes `"42"`). A recording plays only when the matching
  type is `audio`: set `greeting_type` on the node, or
  `transition_speech_type` on the edge.
- Read `get_node_type` only for fields or node types the SDK reference does
  not cover.
- A node answers from a document only if its prompt tells the agent when to use
  the knowledge base. Add the binding and that instruction together.
- If the document or recording does not exist yet, add it to
  `configuration_gaps`.
