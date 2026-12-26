# Dograh assistant harness

One model and tool loop, shared by the assistant inside the product and the
specialists it hands conversations to:

| Specialist | Its job |
|---|---|
| `assistant` | Answers questions about Dograh and about the account. Has every new conversation and hands anything else to the specialist whose job it is |
| `builder` | Plans and writes a new agent, and changes the open one |
| `calls` | Reads past calls and finds what went wrong |
| `telephony` | Phone numbers, providers, routing, and what is missing to take or place calls |
| `voice` | An agent's voice, speech recognition and language model |
| `integrations` | The tools agents call, and saved credentials |
| `knowledge` | Knowledge-base documents and recorded audio |

Each has its own system prompt and its own tools on top of the ones all share.
One of them has a conversation at a time. This file describes what the code
does.

## How a request is routed

Nothing classifies a message before a model sees it, and the assistant is not
told which page the user is on. Three things decide who answers:

1. **The assistant starts.** Every conversation's first model call is the
   assistant's, with its prompt and the shared tools only. It reads the request
   and either answers it (a question about Dograh or the account) or calls
   `hand_over` with a specialist's name.
2. **A starting choice.** The empty conversation offers a few choices ("Look at
   recent calls"). A tap sends the request with `capability`, the name of the
   specialist the choice belongs to, and the conversation starts with that
   specialist: the user said what they want, so no call is spent on routing.
   A choice tapped on a later message gives the conversation to its specialist
   then. See `registry.starting_holder`.
3. **Whoever has the conversation.** Every prompt lists the other specialists,
   one line each, generated from the registry. When the next request is
   another one's job, the specialist that has the conversation hands it over.

A draft carried over from an unsaved conversation is the one exception to the
first rule: it is the builder's unfinished work, so the builder has it.

### The handover

`hand_over` takes the name of a specialist. It sets `holder`, and from the next
model call that specialist's prompt and tools are sent. Nothing is summarised
or passed on: the specialist reads the same message history, so the user's
words and anything already found reach it unchanged. It keeps the conversation
until the work moves to another one's job. Nobody hands a conversation back to
the assistant, because every specialist has the shared tools and answers
questions about Dograh and the account itself.

- The handover shares a batch with no other tool call.
- A specialist cannot hand a conversation to itself, and a request is handed
  over at most three times (`MAX_HANDOVERS_PER_TURN`); after that whoever has
  it answers.
- A tool that belongs to another specialist is answered with `blocked` and the
  name of the specialist to hand over to.
- A draft that was changed and has not passed validation is not handed over:
  only the builder can check it.
- A specialist that is not deployed is not listed and cannot be handed to.

`holder` records who has the conversation. `mode` records what may be written:

| Mode | Who | What can be written |
|---|---|---|
| `assist` | Anyone but the builder | Nothing in an agent's flow. The open agent's notes. Behind approval, by the specialist whose job it is: the open agent's voice settings, and tools that belong to the organisation (`create_tool`, `update_tool`) |
| `plan` | The builder, with no agent to write to | Nothing in a flow yet. A brief is asked for and approved |
| `build` | The builder, with an agent open or a brief approved | The draft, and everything behind approval |

A question that reaches the builder is answered without a brief: planning
produces one only when the user asked for an agent. Approval says once that
planning is over.

## Modules

| File | Owns |
|---|---|
| `registry.py` | The specialists, the packs of tools, write tiers, `HARNESS_VERSION` |
| `agent.py` | The loop, the local tools, the policy gate, approvals |
| `prompt.py`, `assets/specialists/`, `assets/shared_*.md`, `assets/toolkits/` | One system prompt per specialist and the rules they share, the opening message, toolkit instructions |
| `context.py` | Compaction, result paging, fencing of untrusted text |
| `service.py` | A turn: first or later message, resume, the session shown to the UI |
| `conversations.py` | Rollover, history, continue, undo, restore, notes and checklist |
| `receipts.py` | What ran in a turn, and the status line under a reply |
| `tool_errors.py` | Typed tool failures |
| `execution.py` | Durable admission, worker, events |
| `tracing.py` | One trace per user turn |
| `evals/` | Eval cases, code graders, live runner |

## Specialists and toolkits

A specialist is one entry in `registry.SPECIALISTS`: a name, its job in one
line, a hint that tells its job apart from a neighbour's, the packs of tools it
always has, the toolkits it may load, a progress line and its eval cases. Its
prompt is `assets/specialists/<name>.md`. The list of specialists in every
prompt is generated from these entries, so it cannot drift from the code.

A pack is a group of tools with a tier each. `core` and `product_help` are
shared: every specialist reads agents across the account, reads the docs, asks
the user and hands over. Every other pack is one specialist's job and is
always bound for it.

A toolkit is a pack a specialist loads only when its own job reaches it. The
builder has two: `tools_integrations` and `knowledge`, for giving the open
agent a tool or a document. It loads one with `load_toolkit`, or by calling one
of its tools, and receives the instructions in `assets/toolkits/<name>.md` plus
`<name>.builder.md`. A loaded toolkit stays for the conversation and is not
carried to a specialist that takes over. The same two packs are the whole job
of `integrations` and `knowledge`, which read the first file in their system
prompt. They are left out of the builder's list of specialists, because the
builder does that work itself instead of passing a build back and forth.

A specialist's tool list never changes with the mode. A call that cannot run is
answered with a typed, fixable error:

- `not_loaded`: the toolkit is loaded and its instructions returned; the call
  did not run.
- `blocked`: the state forbids it, with what to do instead. Another
  specialist's tool says who to hand over to; a draft edit with no agent open
  says how to get one.
- `agent_required`: a read that needs an agent was called with none open and
  none named.
- `unknown_tool`: the bound tools and the list of specialists.

A specialist is offered only when one of its own tools is deployed. Adding one
means adding MCP tools, a registry entry and a prompt file; the loop does not
change. `registry_problems()` is asserted empty in tests.

One agent at most is open in a conversation, and only it can be changed. Reads
reach any agent of the organisation: tools marked `agent_scoped` use the open
agent when the model leaves `workflow_id` out and the named one when it does
not. The MCP tools scope every lookup to the organisation. Results of tools
marked `untrusted` are wrapped in an
`<untrusted_data>` block. Results of tools marked `sensitive` (call data) are
left out of traces and are not copied into stored results. Reading what was said
on a call (`get_call_transcript`, and the `timeline` section of `get_call`)
sends the callers' words to the assistant's model provider. The calls prompt
tells the specialist to read them only when the user asks about calls and the
answer depends on what was said; no code enforces this.

## Write tiers

| Tier | Behaviour |
|---|---|
| Read | Runs without asking |
| Draft edit (`patch_workflow`, `write_workflow`) | Needs `build` mode. Applies to the working copy and validates. An existing agent's draft is saved when the turn ends; the user can undo it |
| Outside the draft (`create_tool`, `update_tool`, `update_agent_settings`, replacing a saved agent) | An `approval` interrupt with a readable preview. Nothing changes unless the user approves; a rejection returns the user's reason to the model |

An approval is bound to the exact arguments: on resume LangGraph replays the tool
call with the checkpointed arguments. A settings change is first run as a dry run
so the card can show old and new values, and the save is held to those changes:
if the settings moved while the card was open and the change would now do
anything else, it is refused and the model asks again with a new card. A saved
settings change sends the same `saved` event as a saved draft, so the page
showing the agent reloads what it holds.

## Context

Each specialist's system prompt is the same for every conversation of a
deployment. It holds that specialist's job and nothing about the others' work:
the assistant's says nothing about how to build, so no request is pushed toward
a build, and only the builder's holds the plan, write and edit procedure and
the SDK reference. The rules all of them follow (the open agent, approvals,
tool results, handing over, notes, replies) are written once in
`assets/shared_*.md` and included in each, so they cannot drift. A handover
changes the system prompt and the tools, so the provider's cache of that
conversation's prefix is lost once, on that call; the new specialist's prompt
is itself a prefix every one of its conversations shares. With no agent open,
a conversation's first message is the user's request and nothing else. With
one open, the agent notes, the open checklist items and the source come before
the request; the source is what says an agent is open. Later turns are
appended: the request, and only what changed (the source, if the agent was
edited outside the chat). The source is not resent after the builder's own
save. Nothing about the page is sent: the panel does not report it, and no
tag says which agent is open or whether one is.

When the turns after the opening exceed 80,000 characters, the oldest complete
exchanges are replaced by one summary built from the messages themselves, with
the current source. The cut is stored, so the prefix is stable between
compactions. Large tool results show an 8,000-character preview and are paged
with `read_tool_result`; a toolkit's instructions are never cut, and a
summary gives them again if the message that carried them was summarised. The
system prompt, the opening and the newest request are marked for provider
caching. Set `BUILDER_PROMPT_CACHE_ENABLED=false` to
turn the markers off.

## Conversations

A conversation is a row in `workflow_builder_conversations`; its id is the
session id of the checkpoint thread. Conversations are private to their user.

- A conversation attached to an agent ends after
  `BUILDER_CONVERSATION_IDLE_HOURS` (default 4) without activity, when the user
  starts a new one, or when `HARNESS_VERSION` changes. A run in progress keeps
  it open. A conversation whose agent was never saved does not end by idling,
  because its draft exists nowhere else.
- The display transcript, a summary and the change counts are stored at the end
  of each turn. A closed conversation is shown from that record.
- "Continue from this" starts a new conversation that opens with the old one's
  summary, and carries over a draft that was never saved.
- Each save records the agent before it. "Undo" restores that draft while the
  agent is unchanged since. "Restore" saves the agent as it was before the
  conversation's first change.
- Agent notes (2,000 characters, three sections) and the setup checklist live in
  `workflow_builder_agent_memory`, one row per agent. They are loaded into every
  new conversation and editable by the user. Everyone who can open the agent
  shares them, so the end of a turn writes back only the note sections and the
  checklist that turn changed (the state keeps what it started from in
  `memory_base`). Note sections are merged in one statement, so an edit a
  teammate saved to another section meanwhile is kept.
- Opening an agent closes the user's previous conversation and opens the new
  one in one transaction under a lock, so two tabs end up in the same
  conversation. A turn is admitted only into a conversation that exists, read
  under a row lock, so a delete and an admission cannot interleave.
- Checkpoints of closed conversations are deleted after
  `BUILDER_CHECKPOINT_RETENTION_DAYS` (default 30) by a daily ARQ job, in
  batches. The checkpoint of a draft that was never saved as an agent is kept,
  because it is the draft's only copy. Deleting a conversation removes its
  transcript, checkpoints and runs.
- Sessions from before this table became closed conversations in migration
  `c41e7a905b3d`. Their transcript and title are built from the checkpoint the
  first time they are listed.

Bump `HARNESS_VERSION` when tools, state or prompts change in a way an open
conversation cannot absorb. Older conversations then become read-only, so no
code is kept to resume old checkpoints.

## Verification

`write_workflow`, `patch_workflow` and `preview_workflow` validate through
`preview_workflow_code`, which adds lint rules from `services/workflow/lint.py`
(a template the renderer cannot render, which a call would speak aloud as
written, is an error that names the supported forms) and returns `warnings` and
`rendered`: each greeting and transition speech with sample values and with
every variable missing. Three failed validations in
a row end the turn and keep the working copy.

The status line under a reply ("Applied 2 edits. Validated. Not tested on a
call.") is built by the harness from the turn's receipts, not written by the
model.

## Durable execution

HTTP admits a request in PostgreSQL before enqueuing an ARQ job. A request ID is
idempotent and only one run per organisation/user/session can be active. Workers
hold a PostgreSQL session lock to exclude duplicate delivery, record ordered
events, and recover checkpointed work after restart. A periodic sweep requeues
abandoned runs or admissions made during a Redis outage, with a three-attempt
recovery limit. Long-lived run and checkpoint locks detach their connections
from the shared pool so model and tool queries can still acquire connections.

SSE only subscribes to persisted progress. Closing a browser does not cancel
work. GET events accepts `after` or `Last-Event-ID`; Stop sets a durable
cancellation flag. Tool create/update commits its replay receipt in the same
transaction as the mutation, keyed by the server's authenticated interrupt
identity.

A message opens a trace and stores its trace context on the conversation. The
answers, approvals and recoveries that finish that turn join the same trace.
Token counts, cached tokens, who had the conversation (`builder.holder`), the
mode, loaded toolkits, receipts and tool error kinds are separate span
attributes. Every model call carries `builder_holder` in its metadata, so a
trace shows whose prompt and tools each call was made with.

Apply migration `c41e7a905b3d` and restart both API and ARQ workers when
deploying.

## Evals and tests

Unit and integration tests use a scripted model and never call inference:

```sh
source venv/bin/activate
set -a && source api/.env.test && set +a
python -m pytest api/tests/test_workflow_builder*.py api/tests/test_workflow_lint.py
```

`evals/cases.json` holds the eval cases, written from scratch. The regression
suite covers failures that should stay fixed; the capability suite covers what
no specialist can do yet. A case may tap a starting choice, and may leave its
agent unopened (`"open": false`). Most
cases check who the request was handed to (`handed_to`, `not_handed_to`,
`no_handover`, `held_by`) as well as what was done. Graders are code checks on
the source, receipts, tool calls and reply. The case file and graders are
checked in tests without a model.
To run cases with real inference against a seeded development organisation:

```sh
set -a && source api/.env && set +a
python -m scripts.evaluate_builder --organization-id 7 --user-id 3 --trials 3
```

This spends credits and creates, then archives, agents named `[eval] …`.

`scenarios.py` is the text-only call rehearsal used by
`scripts.evaluate_builder_scenarios`. It is a developer utility and is not
offered to the builder model.
