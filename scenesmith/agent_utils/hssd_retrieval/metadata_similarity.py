"""Lexical lookup for small, curated asset subsets; not CLIP similarity."""

import re

from scenesmith.agent_utils.hssd_retrieval.data_loader import HssdPreprocessedData


def words(text: str) -> set[str]:
    return {
        word[:-1] if word.endswith("s") else word
        for word in re.findall(r"[a-z]+", text.lower())
    }


def get_metadata_candidates(
    text_description: str,
    preprocessed_data: HssdPreprocessedData,
    category: str,
    top_k: int,
) -> list[tuple[str, float]]:
    """Match WordNet category labels first, then asset names; no model downloads.

    Returns a lexical score in the existing candidate score field. This limited
    backend is intended for explicit English nouns such as table and chair.
    """
    query = words(text_description)
    # Common indoor synonyms used by the designer, mapped to HSSD labels.
    for synonym, canonical in {
        "couch": "sofa",
        "bookshelf": "bookcase",
        "bookshelve": "bookcase",
        "nightstand": "nightstand",
        "television": "tv",
    }.items():
        if synonym in query:
            query.add(canonical)
    if {"office", "chair"} <= query:
        query.add("swivel")
    if {"side", "table"} <= query:
        query.add("end")
    allowed = preprocessed_data.object_categories.get(category, [])
    scores = {}
    matching_labels = []
    for key in allowed:
        labels = words(re.sub(r"\.[a-z]\.\d+", "", key).replace("_", " "))
        if labels and labels <= query:
            matching_labels.append(len(labels))
    specificity = max(matching_labels, default=0)
    for key in allowed:
        labels = words(re.sub(r"\.[a-z]\.\d+", "", key).replace("_", " "))
        # A coffee table must not tie with every generic table or floor lamp.
        # When a category matches completely, keep the most specific category.
        if specificity and (not labels <= query or len(labels) < specificity):
            continue
        label_score = len(query & labels) / max(len(labels), 1)
        for entry in preprocessed_data.metadata_by_wordnet.get(key, []):
            names = words(entry.name)
            name_score = len(query & names) / max(len(names), 1)
            score = 0.9 * label_score + 0.1 * name_score
            if score > 0:
                scores[entry.mesh_id] = max(scores.get(entry.mesh_id, 0), score)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))[:top_k]
