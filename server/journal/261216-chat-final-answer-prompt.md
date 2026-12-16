# The chat's final call asks for the answer

> Purpose
>
> Records why the first fix for the empty chat reply (`261216-chat-answers-at-round-cap.md`) did not hold in
> production, and the second half of the fix.

## 1. What the live check showed

After the deploy at 15:50 CET on 2026-12-16, a question asked through image-roll's Ask ran three tool rounds. The
server logged `chat_round_cap` and made the final call with `tool_choice` `none`. The model returned one output token
and no text, and the reply was empty again (`reply_len=0`, 14.7 s). `tool_choice` `none` stops tool use, but alone it
does not make the model write when its last user turn holds only tool results.

## 2. The change

1. Before the final call, the server adds one text block after the tool results in the last user turn:
   `CHAT_FINAL_ANSWER_PROMPT`, which asks for the answer from the results, or for what they show and what is missing.
   The API allows text after `tool_result` blocks in the same turn.
2. `chat_complete` and `chat_stream_complete` now log `stop_reason`, so an empty reply says how the model ended.

## 3. Tests

`MuteAtCapModel` in `tests/test_public_chat.py` behaves as production did: with `tool_choice` `none` and no text in
the last turn it returns no text. `test_chat_final_call_asks_the_model_to_answer_after_the_tool_results` failed with
`assert '' == 'The answer.'` before the change and passes after. The earlier fake, which answered whenever
`tool_choice` was `none`, assumed the behaviour the API did not show.

## 4. Check

Ask the same question through image-roll's Ask after the deploy. `reply_len` above 0 and the `stop_reason` in the
log settle it.
