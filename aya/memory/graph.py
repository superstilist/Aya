"""Pure-Python Gram-PCA projection for the memory 3D viewer."""

from __future__ import annotations

import math
import time
from typing import Any


def _center(vectors: list[list[float]]) -> list[list[float]]:
    if not vectors:
        return []
    dimensions = min(len(vector) for vector in vectors)
    count = len(vectors)
    means = [
        sum(float(vector[index]) for vector in vectors) / count
        for index in range(dimensions)
    ]
    return [
        [float(vector[index]) - means[index] for index in range(dimensions)]
        for vector in vectors
    ]


def _gram(matrix: list[list[float]]) -> list[list[float]]:
    count = len(matrix)
    dimensions = len(matrix[0]) if matrix else 0
    result = [[0.0] * count for _ in range(count)]
    for row in range(count):
        for column in range(row, count):
            total = 0.0
            for index in range(dimensions):
                total += matrix[row][index] * matrix[column][index]
            result[row][column] = total
            result[column][row] = total
    return result


def _jacobi_eigen(values: list[list[float]]) -> tuple[list[float], list[list[float]]]:
    """Cyclic Jacobi eigen-decomposition for a small symmetric matrix."""
    count = len(values)
    matrix = [row[:] for row in values]
    vectors = [[1.0 if row == column else 0.0 for column in range(count)] for row in range(count)]
    for _ in range(30):
        off_diagonal = sum(
            matrix[row][column] ** 2
            for row in range(count)
            for column in range(count)
            if row != column
        )
        if off_diagonal < 1e-12:
            break
        for p in range(count - 1):
            for q in range(p + 1, count):
                pq = matrix[p][q]
                if abs(pq) < 1e-15:
                    continue
                tau = (matrix[q][q] - matrix[p][p]) / (2.0 * pq)
                t = (
                    math.copysign(1.0, tau) / (abs(tau) + math.sqrt(1.0 + tau * tau))
                    if tau
                    else 1.0
                )
                c = 1.0 / math.sqrt(1.0 + t * t)
                s = t * c
                app = matrix[p][p]
                aqq = matrix[q][q]
                matrix[p][p] = app - t * pq
                matrix[q][q] = aqq + t * pq
                matrix[p][q] = matrix[q][p] = 0.0
                for k in range(count):
                    if k != p and k != q:
                        akp = matrix[k][p]
                        akq = matrix[k][q]
                        matrix[k][p] = matrix[p][k] = c * akp - s * akq
                        matrix[k][q] = matrix[q][k] = s * akp + c * akq
                    vkp = vectors[k][p]
                    vkq = vectors[k][q]
                    vectors[k][p] = c * vkp - s * vkq
                    vectors[k][q] = s * vkp + c * vkq
    return [matrix[index][index] for index in range(count)], vectors


def gram_pca(vectors: list[list[float]], dimensions: int = 3) -> list[list[float]]:
    """Project vectors into `dimensions` components using the Gram matrix."""
    if not vectors:
        return []
    count = len(vectors)
    components = max(1, min(int(dimensions), count))
    centered = _center(vectors)
    eigenvalues, eigenvectors = _jacobi_eigen(_gram(centered))
    order = sorted(range(count), key=lambda index: eigenvalues[index], reverse=True)
    order = order[:components]
    result: list[list[float]] = []
    for row in range(count):
        point = []
        for column in order:
            value = eigenvectors[row][column] * math.sqrt(max(0.0, eigenvalues[column]))
            point.append(value)
        while len(point) < int(dimensions):
            point.append(0.0)
        result.append(point)
    return result


def _cosine(left: list[float], right: list[float]) -> float:
    dimensions = min(len(left), len(right))
    if not dimensions:
        return 0.0
    dot = sum(left[index] * right[index] for index in range(dimensions))
    left_norm = math.sqrt(sum(value * value for value in left[:dimensions]))
    right_norm = math.sqrt(sum(value * value for value in right[:dimensions]))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


def build_graph(
    points: list[dict[str, Any]],
    *,
    limit: int = 120,
    neighbours: int = 3,
) -> dict[str, Any]:
    """Build 3D node/edge data from stored vector points."""
    usable = [point for point in points if point.get("vector")][: max(1, int(limit))]
    vectors = [[float(value) for value in point.get("vector") or []] for point in usable]
    coordinates = gram_pca(vectors)
    now = time.time()
    nodes: list[dict[str, Any]] = []
    for index, point in enumerate(usable):
        payload = point.get("payload") or {}
        text = str(payload.get("text") or "").replace("\n", " ").strip()
        age = max(0.0, now - float(payload.get("createdAt") or now))
        recency = math.exp(-age / (86400.0 * 30.0))
        nodes.append(
            {
                "id": str(point.get("entry_id") or index),
                "x": round(coordinates[index][0], 5),
                "y": round(coordinates[index][1], 5),
                "z": round(coordinates[index][2], 5),
                "text": text[:180],
                "label": text[:34] or str(point.get("entry_id") or index),
                "radius": round(3.0 + 8.0 * recency, 2),
                "recency": round(recency, 4),
                "type": str(payload.get("memoryType") or ""),
                "createdAt": payload.get("createdAt", 0),
            }
        )
    edges: list[list[Any]] = []
    for row in range(len(usable)):
        scores = sorted(
            (
                (index, _cosine(vectors[row], vectors[index]))
                for index in range(len(usable))
                if index != row
            ),
            key=lambda pair: pair[1],
            reverse=True,
        )[: max(1, int(neighbours))]
        for index, score in scores:
            if row < index:
                edges.append([row, index, round(score, 4)])
    return {"nodes": nodes, "edges": edges}


__all__ = ["build_graph", "gram_pca"]
