# The chat answers at its tool-round cap

> Purpose
>
> Records why two public chat streams ended with an empty reply, how the loop now forces a text answer at its round
> cap, and what the change leaves alone. Fixes F1 of run `manual-20261216T091407Z`.

## 1. The defect

Both chat loops (`api_chat` and `api_chat_stream` in `server.py`) run while the model asks for a tool and fewer than
`max_tool_iterations` rounds have run. When the call after the last allowed round still asked for a tool, the loop
exited and the reply was the text of a response that held only `tool_use` blocks: an empty string. Production logged
`reply_len=0` at `iterations=3`, the public cap, in 2 of 14 public chat streams in 7 days.

## 2. The change

- `ChatRequest.model_call_kwargs(final=False)` adds `tool_choice={"type": "none"}` when `final` is true. `tools` stays
  in the request, because the history holds `tool_use` blocks.
- Each loop passes `final=True` for the call that follows the last allowed tool round. Earlier calls are unchanged.
- The number of model calls is unchanged: at most `max_tool_iterations + 1`. The call that used to come back with an
  unanswerable `tool_use` now answers.
- The server logs `chat_round_cap` at INFO when it makes that call.

The `{"type": "none"}` shape matches `ToolChoiceNoneParam` in the installed `anthropic` SDK (2.20.0).

## 3. Tests

`tests/test_public_chat.py` drives both endpoints, in public and private scope, with a model that asks for a tool
every time unless `tool_choice` is `none`. Each test checks for non-empty text, for `tool_choice` on the last call
only, and for `max_tool_iterations + 1` calls.

## 4. Not changed

The round caps (10 private, 3 public), the tool results and the compaction of older results.
