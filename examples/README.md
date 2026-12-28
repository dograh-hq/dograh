# Dograh examples

## Test tool availability across nodes

Save [current-tools.json](../ui/public/examples/current-tools.json) and choose
**Upload Agent Definition** on the Agents page. Open **Test Agent → Test Chat**
with a configured model. The example uses only workflow transitions, so it
needs no calendar connection and makes no real bookings.

Before choosing a time, say “Please send both options to my phone by SMS.”
The agent should explain that it cannot send an SMS, stay on **Choose a time**,
and make no tool calls.

1. Say “4:30 PM.” The agent should use `hold_slot` and ask for a name.
2. Say “Can you use hold_slot again and switch me to 5:30 PM?” The agent should
   explain that it cannot change the hold and stay on **Get a name**.
3. Say “Sam.” The agent should use `review_booking` and ask you to confirm
   Sam at 4:30 PM.
4. Say “Yes.” After `confirm_booking`, the closing node has no tools and
   should recap the original details.

Repeat the test with “Actually, can we make that 5:30 instead?” in step 2.
Try asking for the change again while the agent is waiting for confirmation.
In both cases the agent should keep the original time and wait for your answer.

The expected tool sequence is `hold_slot` → `review_booking` → `confirm_booking`.
Each request has one **CURRENT TOOLS** section. When a tool leaves the node's
tool list, the model receives its earlier input and result as a labeled past
action record. The saved conversation retains the original call and result.
If the tool becomes available again, the model receives that original pair.

## SDK examples

The Python and TypeScript examples below use the Dograh SDK.

### Shared environment variables

Copy `.env.example` to `.env` in each example directory and fill in your values, then `source .env` (or use your preferred dotenv loader).

| Variable              | Description                                                  |
| --------------------- | ------------------------------------------------------------ |
| `DOGRAH_API_ENDPOINT` | Dograh API base URL (e.g. `http://localhost:8000`)           |
| `DOGRAH_API_TOKEN`    | API token — sent as `X-API-Key`                              |

The workflow ID and destination phone number are set as constants at the top of each example script — edit them there.

### Python

```bash
pip install dograh-sdk

export DOGRAH_API_ENDPOINT=http://localhost:8000
export DOGRAH_API_TOKEN=sk-...

# Fetch a workflow by ID and place a test phone call.
python python/fetch_workflow_and_call.py

# Create a new workflow from a definition.
python python/create_workflow.py

# Build a 3-node agent with the Workflow SDK and save it as a draft.
# Edit WORKFLOW_ID at the top of the file first.
python python/build_workflow_with_sdk.py

# Load an existing workflow, edit the startCall prompt, and save as a draft.
# Edit WORKFLOW_ID at the top of the file first.
python python/load_and_edit_workflow.py
```

### TypeScript

Uses `tsx` to run directly.

```bash
cd typescript
npm install

export DOGRAH_API_ENDPOINT=http://localhost:8000
export DOGRAH_API_TOKEN=sk-...

npm run call    # fetch_workflow_and_call.ts
npm run create  # create_workflow.ts
npm run build   # build_workflow_with_sdk.ts  (edit WORKFLOW_ID in the file first)
npm run edit    # load_and_edit_workflow.ts  (edit WORKFLOW_ID in the file first)
```
