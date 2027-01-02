"""Choose a readable set of tips from a BLAST that one common species has filled.

Alan 12/31/26 - Job nvs8 (Collybia nuda) took the 50 best MycoMap hits and the 50
best GenBank hits, and 96 of its 99 tips were that one species: its nearest real
relative was MycoMap hit 416. More hits alone would only add more of the same, so a
deep search (500 + 500) is grouped by sequence and each group gets a share of the
tree. Pure functions: no network, no job state.

Grouping is by sequence and never by name. The eastern and western "Collybia nuda"
are only 96% identical, and names on records are often wrong (MycoMap calls nvs8's
own observation C. irina).

BLAST has already aligned every hit to the query, so two hits are compared through
those alignments. Nothing is realigned, and full records are fetched only for the
hits that are kept.
"""

import re
from collections import Counter

import numpy as np

# Two hits at least this similar belong to one group.
GROUP_IDENTITY = 0.99
MAX_TIPS = 100
QUERY_GROUP_TIPS = 15
OTHER_GROUP_TIPS = 4
# A name carried by this many records of a group is a second species as far as anyone
# can tell (Psilocybe allenii beside P. cyanescens), not one misidentified record.
ESTABLISHED_NAME_RECORDS = 3
ESTABLISHED_NAME_TIPS = 4
# One-off names that disagree with their group: kept, because they show a reader
# which records are misidentified, but only a few of them.
ODD_NAME_TIPS = 2
# A hit covering less of the query than this is too short to place in a group.
MIN_QUERY_COVER = 60.0

# When an ordinary search is worth replacing with a deep one.
SATURATED_IDENTITY = 99.0
SATURATED_SHARE = 0.70
SATURATED_MIN_HITS = 40

_BASES = {"A": 1, "C": 2, "G": 3, "T": 4}
_GAP = 5
_UNKNOWN = 6  # an ambiguity code: covered, but never counted as a difference
_CODES = np.full(256, _UNKNOWN, dtype=np.uint8)
for _base, _code in _BASES.items():
    _CODES[ord(_base)] = _code
_CODES[ord("-")] = _GAP

_UNINFORMATIVE_NAME_RE = re.compile(
    r"^(?:uncultured|unidentified|unclassified|environmental|fungal|fungus|fungi)\b", re.I)


def is_saturated(sequences):
    """True when near-identical records of one species fill an import's hit list."""
    by_source = Counter()
    identities = []
    for sequence in sequences or []:
        source = sequence.get("hit_source")
        if source not in ("local", "ncbi"):
            continue
        by_source[source] += 1
        if sequence.get("identity") is not None:
            identities.append(float(sequence["identity"]))
    # A list that ended by itself has nothing further down to find.
    if not identities or max(by_source.values()) < SATURATED_MIN_HITS:
        return False
    close = sum(identity >= SATURATED_IDENTITY for identity in identities)
    return close / len(identities) >= SATURATED_SHARE


def _align_to_query(hits, query_length):
    """Rows of base codes over the query's positions, plus what is inserted between them."""
    rows = np.zeros((len(hits), query_length), dtype=np.uint8)
    inserted = np.zeros((len(hits), query_length), dtype=np.int64)
    for index, hit in enumerate(hits):
        query = np.frombuffer(hit["query_aligned"].encode("ascii", "replace"), dtype=np.uint8)
        subject = np.frombuffer(hit["subject_aligned"].encode("ascii", "replace"), dtype=np.uint8)
        if len(query) != len(subject):
            continue
        in_query = query != ord("-")
        start = hit["query_from"] - 1
        end = start + int(in_query.sum())
        if start < 0 or end > query_length:
            continue
        rows[index, start:end] = _CODES[subject[in_query]]
        if not in_query.all():
            positions = start + np.cumsum(in_query) - 1
            for position in np.unique(positions[~in_query]):
                text = subject[(positions == position) & ~in_query].tobytes()
                inserted[index, max(0, position)] = hash(text) or 1
    return rows, inserted


def _identity_to(row, row_inserted, rows, inserted):
    """Identity of one hit to every other over the stretch both cover.

    Each run of missing or extra bases counts as one difference, however long.
    """
    both = (row > 0) & (rows > 0)
    overlap = both.sum(axis=1)
    different = both & (row != rows) & (row != _UNKNOWN) & (rows != _UNKNOWN)
    gap = different & ((row == _GAP) | (rows == _GAP))
    runs = gap.copy()
    runs[:, 1:] &= ~gap[:, :-1]
    extra = both & (row_inserted != inserted)
    differences = (different & ~gap).sum(axis=1) + runs.sum(axis=1) + extra.sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(overlap > 0, 1 - differences / np.maximum(overlap, 1), 0.0)


def group_hits(hits, query_length, *, min_identity=GROUP_IDENTITY):
    """Groups of near-identical hits, nearest to the query first.

    Each group is ``{"members": [hit index, ...], "identity": to the query}``. The
    first group is the query's own, even if no hit falls in it. A group grows around
    its commonest sequence, so a noisy read joins the clean one it came from.
    """
    rows, inserted = _align_to_query(hits, query_length)
    copies = Counter()
    keys = []
    for index in range(len(hits)):
        key = (rows[index].tobytes(), inserted[index].tobytes())
        keys.append(key)
        copies[key] += 1
    first_of = {}
    for index, key in enumerate(keys):
        first_of.setdefault(key, index)
    unique = list(first_of.values())
    unique_rows, unique_inserted = rows[unique], inserted[unique]

    # The query's own row: hits are aligned to it, so rebuild it from their Hsp_qseq.
    query_row = np.full(query_length, _UNKNOWN, dtype=np.uint8)
    for hit in hits:
        bases = np.frombuffer(
            hit["query_aligned"].replace("-", "").encode("ascii", "replace"), dtype=np.uint8)
        start = hit["query_from"] - 1
        if 0 <= start and start + len(bases) <= query_length:
            query_row[start:start + len(bases)] = _CODES[bases]
    none_inserted = np.zeros(query_length, dtype=np.int64)
    to_query = _identity_to(query_row, none_inserted, unique_rows, unique_inserted)

    order = sorted(range(len(unique)),
                   key=lambda i: (-copies[keys[unique[i]]], -to_query[i], unique[i]))
    best = to_query.copy()
    owner = np.zeros(len(unique), dtype=int)
    centres = [None]
    is_centre = np.zeros(len(unique), dtype=bool)
    for i in order:
        if best[i] >= min_identity or is_centre[i]:
            continue
        centres.append(i)
        is_centre[i] = True
        similarity = _identity_to(unique_rows[i], unique_inserted[i], unique_rows, unique_inserted)
        similarity[is_centre] = 0.0
        closer = similarity > best
        best[closer] = similarity[closer]
        owner[closer] = len(centres) - 1
        best[i], owner[i] = 1.0, len(centres) - 1

    owner_of_key = {keys[unique[i]]: int(owner[i]) for i in range(len(unique))}
    members = {}
    for index, key in enumerate(keys):
        members.setdefault(owner_of_key[key], []).append(index)
    groups = [{"members": members.get(0, []), "identity": 1.0}]
    groups.extend(sorted(
        ({"members": members[number], "identity": float(to_query[centre])}
         for number, centre in enumerate(centres) if number and members.get(number)),
        key=lambda group: -group["identity"]))
    for group in groups:
        group["copies"] = {index: copies[keys[index]] for index in group["members"]}
    return groups


def name_key(taxon):
    """What a hit's name says about its species, or "" when it says nothing.

    Synonyms in two genera share an epithet (Lepista nuda, Collybia nuda), so a
    binomial is known by its epithet without the gender ending. Provisional names
    ("Clitocybe sp. 'CA04'") are species too; "Clitocybe sp." alone is not.
    """
    text = re.sub(r"[\"'‘’“”]", "", str(taxon or "")).strip()
    if not text or _UNINFORMATIVE_NAME_RE.match(text):
        return ""
    words = [word for word in text.split() if word.lower() not in ("cf.", "aff.", "cf", "aff")]
    if len(words) < 2:
        return ""
    if words[1].lower().rstrip(".") in ("sp", "spp", "species"):
        provisional = " ".join(words[2:3])
        return f"{words[0]} {provisional}".lower() if re.search(r"\d", provisional) else ""
    epithet = words[1].lower()
    if not re.fullmatch(r"[a-z-]{3,}", epithet):
        return ""
    return re.sub(r"(?:us|um|is|a|e)$", "", epithet) if len(epithet) > 5 else epithet


def _pick(group, hits, wanted, taken, places, limit):
    """Up to ``limit`` of ``wanted``: common sequences, spread over places and sources."""
    copies = group["copies"]
    sources = Counter()
    variants = Counter()
    picked = []
    pool = [index for index in wanted if index not in taken]
    while pool and len(picked) < limit:
        index = min(pool, key=lambda i: (
            # GenBank and MycoMap take turns; MycoMap's hits alone say where they are from.
            sources[hits[i]["source"]],
            places[hits[i].get("place") or ""] if hits[i].get("place") else 1,
            variants[copies[i], round(hits[i]["identity"], 1)],
            -copies[i],
            -hits[i]["identity"],
            i,
        ))
        pool.remove(index)
        picked.append(index)
        taken.add(index)
        reference = hits[index].get("observation")
        if reference:
            # One tip per observation: its GenBank record would be merged with it later.
            pool = [i for i in pool if hits[i].get("observation") != reference]
        if hits[index].get("place"):
            places[hits[index]["place"]] += 1
        sources[hits[index]["source"]] += 1
        variants[copies[index], round(hits[index]["identity"], 1)] += 1
    return picked


def choose_tips(hits, query_length, *, max_tips=MAX_TIPS, keep_observation=""):
    """Which hits to put in the tree, and what each group was cut down from.

    ``hits`` need ``query_aligned``, ``subject_aligned``, ``query_from``,
    ``identity``, ``source``, ``taxon`` and, when known, ``place`` and
    ``observation``. Returns ``(kept indexes, summary rows)``, one row per group
    that has a tip: ``{"name", "identity", "kept", "total"}``.
    """
    groups = group_hits(hits, query_length)
    kept = []
    rows = []
    postponed = []

    def add(group, is_query_group):
        by_name = {}
        for index in group["members"]:
            by_name.setdefault(name_key(hits[index].get("taxon")), []).append(index)
        unnamed = by_name.pop("", [])
        ranked = sorted(by_name.items(), key=lambda item: -len(item[1]))
        limit = QUERY_GROUP_TIPS if is_query_group else OTHER_GROUP_TIPS
        room = max_tips - len(kept)
        taken = set()
        places = Counter()
        picked = [index for index in group["members"]
                  if keep_observation and hits[index].get("observation") == keep_observation]
        taken.update(picked)
        if ranked:
            picked += _pick(group, hits, ranked[0][1], taken, places, limit - len(picked))
        odd = 0
        for _name, members in ranked[1:]:
            if len(members) >= ESTABLISHED_NAME_RECORDS:
                extra = ESTABLISHED_NAME_TIPS if is_query_group else ESTABLISHED_NAME_TIPS // 2
            elif is_query_group and odd < ODD_NAME_TIPS:
                extra, odd = 1, odd + 1
            else:
                continue
            picked += _pick(group, hits, members, taken, places, extra)
        if len(picked) < limit and (is_query_group or not ranked):
            picked += _pick(group, hits, unnamed, taken, places,
                            min(limit - len(picked), limit if not ranked else ODD_NAME_TIPS))
        picked = picked[:room]
        if not picked:
            return
        kept.extend(picked)
        label = Counter(
            str(hits[index].get("taxon") or "").strip()
            for index in (ranked[0][1] if ranked else group["members"])
        ).most_common(1)[0][0]
        rows.append({
            "name": label or "Unnamed",
            "identity": round(100 * group["identity"], 1),
            "kept": len(picked),
            "total": len(group["members"]),
            "query_group": is_query_group,
        })

    for number, group in enumerate(groups):
        if len(kept) >= max_tips:
            break
        if not group["members"]:
            continue
        # One unnamed read on its own is more often sequencing noise than a species.
        # It waits until every group with a name or a second record has its tips.
        if number and len(group["members"]) == 1 and not name_key(
                hits[group["members"][0]].get("taxon")):
            postponed.append(group)
            continue
        add(group, number == 0)
    for group in postponed:
        if len(kept) >= max_tips:
            break
        add(group, False)
    rows.sort(key=lambda row: (not row["query_group"], -row["identity"]))
    return kept, rows
