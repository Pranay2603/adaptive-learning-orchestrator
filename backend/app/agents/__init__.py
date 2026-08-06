"""The agents.

One module each, with a Pydantic input/output contract (ADR-009):

``architect``       topic -> retrieved sources -> validated, cited concept DAG
``diagnostician``   adaptive probing -> a mastery baseline over the whole graph
``planner``         DAG frontier -> an ordered session plan (deterministic, ADR-027)
``tutor``           one concept, one mode, grounded in retrieved sources
``assessor``        item generation, rubric grading, misconception naming

The Progress Tracker is not here: it is a graph node, and it is arithmetic
rather than an agent (ADR-013).
"""
