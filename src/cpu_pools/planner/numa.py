# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Find and enumerate optimal NUMA distributions."""

from collections.abc import Iterator
from dataclasses import dataclass

from .models import CPUPlannerError, _Layout


@dataclass
class _FlowEdge:
    destination: int
    reverse: int
    capacity: int
    cost: int


def _minimum_numa_score(
    totals: tuple[int, ...],
    preferred: tuple[tuple[int, ...], ...],
    capacities: tuple[int, ...],
    layout: _Layout,
) -> int:
    """Solve the absolute-deviation transportation problem by min-cost flow."""
    group_count, node_count = len(totals), len(capacities)
    source, sink = group_count + node_count, group_count + node_count + 1
    graph: list[list[_FlowEdge]] = [[] for _ in range(sink + 1)]

    def edge(start: int, end: int, capacity: int, cost: int) -> None:
        graph[start].append(_FlowEdge(end, len(graph[end]), capacity, cost))
        graph[end].append(_FlowEdge(start, len(graph[start]) - 1, 0, -cost))

    minima = tuple(int(capacity > 0) for capacity in capacities)
    score = 0
    for group, total in enumerate(totals):
        minimum = minima if layout.groups[group] == "housekeeping" else (0,) * node_count
        edge(source, group, total - sum(minimum), 0)
        for node, capacity in enumerate(capacities):
            baseline = minimum[node]
            score += abs(baseline - preferred[group][node])
            cheaper = max(0, preferred[group][node] - baseline)
            # Each core reduces deviation until the preference, then increases it.
            edge(group, group_count + node, cheaper, -1)
            edge(group, group_count + node, capacity, 1)
    for node, capacity in enumerate(capacities):
        edge(group_count + node, sink, capacity - minima[node], 0)

    remaining = sum(totals) - sum(minima)
    while remaining:
        distance: list[int | None] = [None] * len(graph)
        parents: list[tuple[int, int] | None] = [None] * len(graph)
        distance[source] = 0
        for _ in range(len(graph) - 1):
            changed = False
            for start, edges in enumerate(graph):
                start_distance = distance[start]
                if start_distance is None:
                    continue
                for index, item in enumerate(edges):
                    candidate = start_distance + item.cost
                    destination_distance = distance[item.destination]
                    if item.capacity > 0 and (
                        destination_distance is None or candidate < destination_distance
                    ):
                        distance[item.destination] = candidate
                        parents[item.destination] = (start, index)
                        changed = True
            if not changed:
                break
        sink_distance = distance[sink]
        if sink_distance is None:
            raise CPUPlannerError("Cannot satisfy per-node housekeeping and group totals")
        amount, current = remaining, sink
        path: list[tuple[int, int]] = []
        while current != source:
            parent = parents[current]
            if parent is None:
                raise CPUPlannerError("Incomplete NUMA allocation path")
            start, index = parent
            path.append((start, index))
            amount = min(amount, graph[start][index].capacity)
            current = start
        for start, index in path:
            item = graph[start][index]
            item.capacity -= amount
            graph[item.destination][item.reverse].capacity += amount
        remaining -= amount
        score += amount * sink_distance
    return score


def _bounded_counts(
    total: int, limits: tuple[int, ...], minima: tuple[int, ...]
) -> Iterator[tuple[int, ...]]:
    if len(limits) == 1:
        if minima[0] <= total <= limits[0]:
            yield (total,)
        return
    low = max(minima[0], total - sum(limits[1:]))
    high = min(limits[0], total - sum(minima[1:]))
    for value in range(low, high + 1):
        for rest in _bounded_counts(total - value, limits[1:], minima[1:]):
            yield (value, *rest)


def _optimal_node_counts(
    totals: tuple[int, ...],
    preferred: tuple[tuple[int, ...], ...],
    capacities: tuple[int, ...],
    score: int,
    layout: _Layout,
) -> Iterator[tuple[tuple[int, ...], ...]]:
    """Enumerate only minimum-NUMA-score matrices, in count tie-break order."""

    node_range = range(len(capacities))
    suffix = [(0,) * len(capacities)]
    for target in reversed(preferred):
        suffix.append(tuple(a + b for a, b in zip(suffix[-1], target, strict=True)))
    suffix.reverse()

    def visit(
        group: int,
        available: tuple[int, ...],
        remaining_score: int,
        rows: tuple[tuple[int, ...], ...],
    ) -> Iterator[tuple[tuple[int, ...], ...]]:
        if group == len(totals):
            if not any(available) and remaining_score == 0:
                yield rows
            return
        minimum = (
            tuple(int(value > 0) for value in capacities)
            if layout.groups[group] == "housekeeping"
            else (0,) * len(capacities)
        )
        limits = tuple(
            min(available[node], preferred[group][node] + remaining_score)
            for node in range(len(capacities))
        )
        minimum = tuple(
            max(minimum[node], preferred[group][node] - remaining_score)
            for node in range(len(capacities))
        )
        for row in _bounded_counts(totals[group], limits, minimum):
            deviation = 0
            for value, target in zip(row, preferred[group], strict=True):
                deviation += abs(value - target)
            budget = remaining_score - deviation
            if budget < 0:
                continue
            rest = tuple(value - used for value, used in zip(available, row, strict=True))
            later = suffix[group + 1]
            lower_bound = 0
            for node in node_range:
                lower_bound += abs(rest[node] - later[node])
            if lower_bound <= budget:
                yield from visit(group + 1, rest, budget, (*rows, row))

    yield from visit(0, capacities, score, ())
