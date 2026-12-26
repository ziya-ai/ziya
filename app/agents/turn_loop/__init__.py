"""The model/tool turn loop (design/stream-loop-decomposition.md).

One turn: call the model, run the tools it asks for, repeat until the model
is done.  ``loop.run_turn`` is the loop; each step it takes is a phase
function in a sibling module, and the values the phases share are on one
``state.TurnState``.

    loop.py        the loop: one call per phase, and the flow between them
    state.py       TurnState, and the flow a phase asks the loop for
    begin.py       before the first model call
    iteration.py   the start of an iteration, up to the open provider stream
    stream.py      reading one model call's stream: the event loop, text, thinking
    stream_tool_call.py   a tool call as it arrives in the stream
    stream_error.py       an error event in the stream
    tools.py       running the tool calls it asked for
    accounting.py  usage, and the messages the next call is sent
    outcome.py     go round again, wait, recover, or end the turn
    recovery.py    a model call that raised
    end.py         after the last iteration
    budget.py, baseline.py, feedback.py   pieces with no loop state of their own

``StreamingToolExecutor._stream_with_tools_impl`` hands over to
``run_turn`` and is passed in as ``executor``.  ``budget``, ``baseline``,
``feedback`` and ``state`` import neither the executor nor the server; the
loop and its phases import the few names the executor module defines.
"""
