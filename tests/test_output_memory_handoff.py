"""Full-cycle regression for the governed, read-only OUTPUT memory handoff."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from market_service.nooa_harness.engine.loop_states import LoopTag, NestedLoop, SubLoop
from tests.test_engine import (
    _TRACK_ASSEMBLE,
    _TRACK_DISCIPLINE,
    _TRACK_FORECAST,
    _TRACK_HYPOTHESIZE,
    _TRACK_INTERPRET,
    _collapse_turn,
    _engine,
    _staged_narration,
    _track_tools,
    _wake,
)
from tests.test_output_authoring import _exact_derive
from tests.test_track_characterization import _evidence_prefix

PRIOR = "HISTORICAL-ONLY-PRIOR-RECALL-SENTINEL"
FRESH = "HISTORICAL-ONLY-FRESH-RECALL-SENTINEL"
TAIL = "TRUNCATED-HISTORICAL-TAIL-SENTINEL"
MEMORY_HEADING = "YOUR MEMORY (historical context only — NEVER evidence;"


def _recall(query, **args):
    return {"name": "memory.recall", "args": {"query": query, **args}}


class OutputMemoryHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def _run_cycle(self, *, prior, collapse_calls, default_has_history=False):
        prefix = _evidence_prefix()
        if prior:
            early_turn = json.loads(prefix[0])
            early_turn["tool_calls"].append(_recall("prior"))
            prefix[0] = json.dumps(early_turn)

        collapse = json.loads(_collapse_turn())
        collapse["tool_calls"] = collapse_calls
        derive = json.loads(_staged_narration("P6", final=True))
        derive["summary"] = "Too short."  # Force the single correction turn.
        derive["tool_calls"] = [_recall("derive-not-allowed")]
        correction = json.loads(_exact_derive())
        correction["tool_calls"] = [_recall("correction-not-allowed")]
        correction["evidence"].append({
            "path": "memory.recall → data[0].content",
            "value": "1", "interpretation": "historical notes are not live evidence",
        })
        answer = {
            "phase": "P6",
            "summary_claims": ["tape"],
            "tool_calls": [_recall("answer-not-allowed")],
        }
        engine, _, _, memory = _engine(llm_responses=[
            *prefix,
            _track_tools(*_TRACK_ASSEMBLE),
            _track_tools(*_TRACK_INTERPRET),
            _track_tools(*_TRACK_FORECAST),
            _track_tools(*_TRACK_HYPOTHESIZE),
            _staged_narration("P6", final=True),
            _track_tools(*_TRACK_DISCIPLINE),
            _staged_narration("P6", final=True),
            json.dumps(collapse),
            json.dumps(derive),
            json.dumps(correction),
            json.dumps(answer),
        ])

        async def read_memory(_session, *, query, **_kwargs):
            if query is None and default_has_history:
                return [SimpleNamespace(content=FRESH, kind="observation")]
            if query == "prior":
                return [SimpleNamespace(content=PRIOR, kind="observation")]
            if query == "fresh":
                return [SimpleNamespace(content=FRESH, kind="observation")] + [
                    SimpleNamespace(content="x" * 1_000, kind="observation")
                    for _ in range(6)
                ] + [SimpleNamespace(content=TAIL, kind="observation")]
            return []

        memory.recall = AsyncMock(side_effect=read_memory)
        memory.remember = AsyncMock()
        memory.forget = AsyncMock()
        memory.stats = AsyncMock()

        # Observe the real dispatcher, including its controller and outcomes.
        dispatch_calls = []
        dispatch_turn = engine._dispatch_turn

        async def observe_dispatch(ctx, st):
            observation = st.controller.observation
            controller = st.controller
            batch = st.runtime.batch(
                st.parsed_current, st.loop_tag, st.dispatch_origin, st.proposal_turn_id)
            await dispatch_turn(ctx, st)
            for request, proposal in batch:
                if (isinstance(request, dict)
                        and str(request.get("name", "")).startswith("memory.")
                        and proposal.status in {"pending", "dispatched"}):
                    dispatch_calls.append((
                        request["name"], request["args"].get("query"), st.loop_tag,
                        observation.nested_loop, observation.sub_loop,
                        controller is ctx.controller, ctx.task_id))

        engine._dispatch_turn = observe_dispatch
        artifact, meta = await engine.narrate_cycle(_wake(), {"decision": "fire"},
                                                    task="output memory handoff")
        self.assertEqual(meta["terminal"], "settled")
        self.assertEqual(meta["passes_per_loop"]["output"], 4)
        self.assertTrue(meta["final_validation"]["correction_used"])
        self.assertEqual(meta["final_validation"]["answer_turn"], "verbalized")
        self.assertIn("The tape readings include mean depth 15", artifact.answer_text)
        self.assertTrue(all(not item["path"].startswith("memory.")
                            for item in artifact.interpretation["evidence"]))
        artifact_json = json.dumps(artifact.to_dict(), default=str)
        for sentinel in (PRIOR, FRESH, TAIL):
            self.assertNotIn(sentinel, artifact_json)

        prompts = [entry["messages"][-1]["content"] for entry in engine.llm.calls]
        output_prompts = []
        for heading in ("OUTPUT COMPOSITION PASS", "CORRECTION TURN", "ANSWER TURN"):
            matches = [prompt for prompt in prompts if prompt.startswith(heading)]
            self.assertEqual(len(matches), 1, heading)
            output_prompts.extend(matches)
        return memory, engine.session_id, dispatch_calls, output_prompts, artifact

    async def test_same_history_reaches_derive_correction_and_answer(self):
        cases = (
            ("default scoped read is empty", False, [], None, [None]),
            ("default scoped read finds history", False, [], FRESH, [None]),
            ("prior read only", True, [], PRIOR, ["prior"]),
            ("fresh read only", False, [_recall("fresh")], FRESH, ["fresh"]),
            ("fresh replaces prior", True, [_recall("fresh")], FRESH, ["prior", "fresh"]),
            ("empty falls back", True, [_recall("empty")], PRIOR, ["prior", "empty"]),
            ("denied falls back", True, [_recall("fresh", symbol="ETHUSDT")], PRIOR, ["prior"]),
            ("later empty keeps fresh", True, [_recall("fresh"), _recall("empty")],
             FRESH, ["prior", "fresh"]),
        )
        for name, prior, requested, selected, reads in cases:
            with self.subTest(name=name):
                memory, session, dispatches, prompts, artifact = await self._run_cycle(
                    prior=prior, collapse_calls=requested,
                    default_has_history=name == "default scoped read finds history")
                if name == "denied falls back":
                    self.assertTrue(any(
                        entry["capability"] == "tool.denied-scope:memory.recall"
                        for entry in artifact.run_record["capability_log"]
                    ))
                output_dispatches = [entry for entry in dispatches if entry[2] == LoopTag.OUTPUT]
                expected_output = (
                    [] if name == "denied falls back" else
                    [requested[0]["args"]["query"]] if requested else
                    [] if prior else [None])
                self.assertEqual([entry[1] for entry in output_dispatches],
                                 expected_output)
                for entry in output_dispatches:
                    self.assertEqual(entry[3:6], (NestedLoop.OUTPUT, SubLoop.COMPOSITION, True))
                self.assertEqual(memory.recall.await_args_list, [
                    call(session, kind=None, query=query, limit=4 if query is None else 8,
                         segment=dispatches[0][-1])
                    for query in reads
                ])

                blocks = []
                for prompt in prompts:
                    self.assertNotIn(TAIL, prompt)
                    for sentinel in (PRIOR, FRESH):
                        if selected == sentinel:
                            self.assertIn(sentinel, prompt)
                        else:
                            self.assertNotIn(sentinel, prompt)
                    if selected is None:
                        self.assertNotIn(MEMORY_HEADING, prompt)
                    else:
                        self.assertEqual(prompt.count(MEMORY_HEADING), 1)
                        block = prompt[prompt.index(MEMORY_HEADING):].split("\n\n", 1)[0]
                        self.assertLess(len(block), 6_200)
                        blocks.append(block)
                self.assertLessEqual(len(set(blocks)), 1)
                if selected == FRESH and requested:
                    self.assertIn("… (truncated)", blocks[0])
                self.assertNotIn('"memory.recall"', prompts[0].split("DISPATCHED TOOL PATHS:")[1])

    async def test_collapse_denies_mutations_stats_and_similarly_named_tools(self):
        memory, _, dispatches, prompts, _ = await self._run_cycle(prior=False, collapse_calls=[
            {"name": "memory.remember", "args": {"content": "must not be written"}},
            {"name": "memory.forget", "args": {"memory_id": "must-not-tombstone"}},
            {"name": "memory.stats", "args": {}},
            {"name": "memory.recall.extra", "args": {"query": "not-an-exact-name"}},
            _recall("fresh"),
        ])
        self.assertEqual([entry[0] for entry in dispatches], ["memory.recall"])
        memory.recall.assert_awaited_once()
        memory.remember.assert_not_called()
        memory.forget.assert_not_called()
        memory.stats.assert_not_called()
        self.assertTrue(all(FRESH in prompt for prompt in prompts))
