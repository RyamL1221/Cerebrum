"""The app's graph (AIOS docs/SECOND_RUNTIME.md, "Minimal reproduction",
item 2): one ``StateGraph`` with a node per agent and a router from
``START`` that the dataset scripts (each turn names its agent). The
run's context (``TurnContext``, frozen) carries the session token and
the turn's id. The graph is compiled with no checkpointer and no store,
so ``runtime.store`` is None in every node and no copy of a turn's state
is kept. A node returns only the reply's text to the graph's state; the
turn's record (its diagnostics, the block) goes to the caller's
``records`` under the turn id, outside state."""
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from typing_extensions import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime


@dataclass(frozen=True)
class TurnContext:
    session_token: Optional[str]
    turn_id: str


class TurnState(TypedDict, total=False):
    agent: str
    input: str
    reply: str


# A node's work: (task input, the run's context) -> the turn's record.
Turn = Callable[[str, TurnContext], Dict[str, Any]]


def build_graph(turns: Dict[str, Turn], records: Dict[str, dict]):
    """The compiled graph over ``turns`` (agent name -> work)."""
    graph = StateGraph(TurnState, context_schema=TurnContext)
    for name, work in turns.items():
        def node(state: TurnState, runtime: Runtime[TurnContext],
                 _work=work) -> Dict[str, Any]:
            record = _work(state["input"], runtime.context)
            records[runtime.context.turn_id] = record
            return {"reply": str(record.get("result", ""))}
        graph.add_node(name, node)
        graph.add_edge(name, END)
    graph.add_conditional_edges(START, lambda state: state["agent"],
                                {name: name for name in turns})
    return graph.compile()


def run_turn(app, records: Dict[str, dict], agent: str, task_input: str,
             session_token: Optional[str], turn_id: str) -> dict:
    """One agent turn as its own graph run; the turn's record."""
    app.invoke({"agent": agent, "input": task_input},
               context=TurnContext(session_token, turn_id))
    return records.pop(turn_id)
