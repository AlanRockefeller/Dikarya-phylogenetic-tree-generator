"""MycoMap's curated names on GenBank-accession labels Dikarya did not build.

Alan 12/21/26 - fetch_fasta_for_accessions() swaps GenBank's organism for
MycoMap.org's curated name on every label Dikarya builds. A header the user
pasted, uploaded or sent through the API never went through it: job ol8k drew
"OM276748 Psilocybe caerulescens" for a record MycoMap files as Psilocybe
zapotecorum, because a script had taken the name straight from NCBI. The worker
now runs this over the final input FASTA (pasted records and BLAST hits alike),
and stores the names that differ so the viewer can list them under the tree.

Only GenBank's own name is ever replaced. A label that carries neither
GenBank's name nor MycoMap's is the user's wording and is left alone. And only
a name MycoMap.org marks as curated replaces it (curated_row_name() in
mycomap_org_service): its uncurated rows are a copy of GenBank's organism that
can be older than GenBank's own.

Alan 1/2/27 - A label can also be behind GenBank itself. A record keeps the title
it was submitted with after its species is published: OM451554, the holotype of
Amanita vidua, is still titled "Amanita sp. PA-2022a", and job 0h47 showed that.
Where no curator has named the record, such a placeholder gives way to the
species in GenBank's organism field (name_placeholder()).
"""

import logging
import re
import time
from typing import Any, Collection, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Ceiling on the NCBI part of one job's check. MycoMap.org's part has its own
# (blast_service.MYCOMAP_CURATION_BUDGET_SECONDS). Past either, the labels stay
# as they are: this is a refinement and must never fail or stall a job.
GENBANK_NAME_BUDGET_SECONDS = 25.0
# Accession tips checked per job. Beyond it the rest keep their labels.
MAX_ACCESSIONS = 1500

DETAILS_KEY = "mycomap_name_details"


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


_QUOTES = "'\"\u2018\u2019\u201c\u201d"
_OPTIONAL_QUOTES = "[" + re.escape(_QUOTES) + "]*"


def _name_pattern(name: str) -> "re.Pattern[str]":
    """``name`` as whole words, any run of whitespace between them.

    Quotation marks are optional on both sides: headers lose them on the way
    into a FASTA, so MycoMap's "Psilocybe sp. 'MX01'" must still be recognised
    in a label reading "Psilocybe sp. MX01" -- or GenBank's "Psilocybe sp."
    would be found there instead and replaced a second time.
    """
    words = []
    for word in name.split():
        core = word.strip(_QUOTES)
        if core:
            words.append(_OPTIONAL_QUOTES + re.escape(core) + _OPTIONAL_QUOTES)
    if not words:
        return re.compile(r"(?!)")
    return re.compile(
        r"(?<![A-Za-z0-9])" + r"\s+".join(words) + r"(?![A-Za-z0-9])", re.IGNORECASE)


# What makes the name before it a shorter form of the label's own: a rank or an
# identification qualifier ("X y var. z", "X cf. y", "X sp. BC01").
_NAME_CONTINUES_RE = re.compile(
    r"\s+(?:(?:var|subvar|subsp|ssp|subf|fo?|forma|cfr?|aff|nr|spp?|nov|x)(?![A-Za-z0-9])|\u00d7)")
# A lowercase word with a Latin ending is a further epithet, unless it is one of
# the words GenBank titles use there ("voucher", "isolate", "gene").
_EPITHET_RE = re.compile(
    r"\s+([a-z]{2,}(?:-[a-z]+)*(?:a|e|i|o|us|um|is|es|os|ns|er|or|ax|ex|ix|on|ys))(?![\w:.\-/#])")
_NOT_EPITHETS = frozenset("""
    voucher vouchers clone clones isolate isolates culture cultures type types
    holotype isotype paratype lectotype neotype epitype syntype topotype isoparatype
    isolectotype isoneotype isoepitype ex-type ex-holotype ex-epitype ex-paratype
    ex-isotype ex-neotype genotype haplotype ribotype morphotype phylotype ecotype
    serotype gene genes genome sample samples complex tester cluster tissue spore
    spores recolte collection collections collector accession mitochondrion
    mitochondria region section subsection site isolation number note notes date code
    fungus basidiomycete ascomycete endophyte ectomycorrhiza ectomycorrhizae
    mycorrhiza mycorrhizae over under near the one some
    culture-collection specimen-voucher herbarium fungi clade lineage private litter
    cytochrome mushroomobserver
""".split())


def _name_continues(name: str, rest: str) -> bool:
    """True when ``rest``, the label after ``name``, goes on naming the taxon.

    Alan 12/23/26 - GenBank's "Inocybe flocculosa" was replaced inside "Inocybe
    flocculosa var. crocifolia", and its bare "Inocybe" inside "Inocybe cf.
    flocculosa", leaving taxa nobody has described ("Inocybe stuntzii var.
    crocifolia").
    """
    if _NAME_CONTINUES_RE.match(rest):
        return True
    # After "sp." or a strain code nothing further is an epithet.
    if not re.fullmatch(r"[A-Za-z-]+", name.split()[-1]):
        return False
    following = _EPITHET_RE.match(rest)
    return bool(following) and following.group(1) not in _NOT_EPITHETS


# "Amanita sp.", with the code GenBank gives an unpublished species ("PA-2022a",
# "21 MH-2017", "T74333-1") or a bare number. Anything else after "sp." is a
# voucher or strain, and is kept.
_PLACEHOLDER_RE = re.compile(
    r"(?P<genus>[A-Z][A-Za-z-]+) sp\.?(?: \(in: [^)]*\))?"
    r"(?:(?P<code> (?:\d{1,2} )?[A-Z][A-Za-z]{0,5}-(?:19|20)\d\d[a-z]{0,2}"
    r"| (?:19|20)\d\d[a-z]| T\d{5,6}-\d{1,3})| \d{1,2})?(?![\w.:/-])")
_SPECIES_RE = re.compile(
    r"[A-Z][a-z-]+ ([a-z][a-z-]+)(?: (?:var|subsp|f)\. [a-z][a-z-]+)?")


def _is_species(name: str) -> bool:
    match = _SPECIES_RE.fullmatch(name)
    return bool(match) and match.group(1) not in _NOT_EPITHETS


def name_placeholder(header: str, token: str, species: Any) -> Optional[str]:
    """``header`` with the "Genus sp." after ``token`` replaced by ``species``, or None.

    None as well when ``species`` is not a species name, and when a quoted name
    follows ("Infundibulicybe sp. 'gibba-PNW02'"): somebody chose that one.
    """
    species = _clean(species)
    body = header[len(token):].lstrip()
    match = _PLACEHOLDER_RE.match(body)
    if not match or not _is_species(species):
        return None
    rest = body[match.end():]
    if rest.lstrip()[:1] in tuple(_QUOTES):
        return None
    from app.services.security_utils import cap_fasta_header

    return cap_fasta_header(f"{token} {species}{rest}") or None


def _plain_words(text: str) -> List[str]:
    return [word.strip(",;()").casefold() for word in text.split()]


def _letters_and_digits(text: Any) -> str:
    return re.sub(r"[\W_]", "", str(text or "")).casefold()


def _is_genbanks_placeholder(header: str, token: str, card: Optional[Dict[str, Any]]) -> bool:
    """True when the label's "Genus sp." is GenBank's wording, not the user's.

    GenBank's own code says so by itself, even where the title has been updated
    since (MycoMap.com's copies still read "Amanita sp. GM-2022a"). Without one,
    what follows has to be the record's voucher, the words of its title, or its
    place and nothing else: in "KF727364 Cortinarius sp. Blue One" the name is
    the user's own, also when the record is from the Blue Mountains.
    """
    match = _PLACEHOLDER_RE.match(header[len(token):].lstrip())
    if not match:
        return False
    if match.group("code"):
        return True
    card = card or {}
    title = _clean(card.get("definition"))
    rest = match.string[match.end():]
    following = _plain_words(rest)[:2]
    if not following:
        titled = _PLACEHOLDER_RE.match(title)
        return bool(titled) and titled.group(0) == match.group(0)
    voucher = _letters_and_digits(card.get("voucher"))
    if len(voucher) > 2 and _letters_and_digits(rest).startswith(voucher):
        return True
    titled = _plain_words(title)
    if match.group("genus").casefold() not in titled:
        return False
    if any(titled[start:start + len(following)] == following for start in range(len(titled))):
        return True
    # Dikarya writes a place as "Pike Co. MS US", so its short words are not in the record.
    place = re.findall(r"[^\W\d_]{3,}", str(card.get("place") or "").casefold())
    named = re.findall(r"[^\W\d_]{3,}", rest.casefold())
    return bool(named) and not re.search(r"\d", rest) and set(named) <= set(place)


def leading_accession(header: str, metadata: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """``(first token, bare accession)`` when the header starts with a GenBank accession.

    record_accession() carries the compact ``MO123456`` rule (a Mushroom
    Observer number unless the record is known to be GenBank's); the extra
    comparison keeps a MycoMap local hit, whose metadata names an accession its
    label does not start with, out of this.
    """
    from app.services.sequence_dedup_service import record_accession

    text = str(header or "").lstrip(">").strip()
    parts = text.split(None, 1)
    if not parts:
        return "", ""
    token = parts[0]
    bare = record_accession(text, metadata or {}).split(".", 1)[0]
    if not bare or bare != token.upper().split(".", 1)[0]:
        return "", ""
    return token, bare


def relabel(header: str, token: str, genbank_name: str, mycomap_name: str
            ) -> Tuple[Optional[str], bool]:
    """``(new header or None, label carries MycoMap's name)``.

    The first is set only when GenBank's name stood in the label and was
    replaced. ``(None, True)`` is a label that already reads MycoMap's name
    (Dikarya built it, or the user typed it); ``(None, False)`` is one that
    names neither, or a record the two sources agree on.
    """
    genbank = _clean(genbank_name)
    mycomap = _clean(mycomap_name)
    if not genbank or not mycomap or genbank.casefold() == mycomap.casefold():
        return None, False
    body = header[len(token):]
    found_genbank = _name_pattern(genbank).search(body)
    found_mycomap = _name_pattern(mycomap).search(body)
    # MycoMap's name inside GenBank's longer one ("X y" in "X y var. z") is
    # GenBank's name standing there, not MycoMap's.
    inside = bool(
        found_genbank and found_mycomap
        and found_genbank.start() <= found_mycomap.start()
        and found_mycomap.end() <= found_genbank.end()
        and found_genbank.span() != found_mycomap.span()
    )
    if found_mycomap and not inside:
        # Also "OR736221 Psilocybe mexicana ISOTYPE of Psilocybe galindoi":
        # the other name is part of what the label says, not the tip's name.
        return None, True
    if not found_genbank or _name_continues(genbank, body[found_genbank.end():]):
        return None, False
    from app.services.security_utils import cap_fasta_header

    replaced = body[:found_genbank.start()] + mycomap + body[found_genbank.end():]
    new_header = cap_fasta_header(token + replaced)
    if not new_header or new_header == header:
        return None, False
    return new_header, True


def _card_organism(card: Optional[Dict[str, Any]]) -> str:
    """GenBank's own organism from a cached tip-record card."""
    if not isinstance(card, dict) or card.get("status") != "ok":
        return ""
    second = str(card.get("common_name") or "")
    if second.startswith("GenBank: "):
        return _clean(second[len("GenBank: "):])
    return _clean(card.get("name"))


def genbank_organisms(accessions: List[str], curated: Dict[str, str],
                      deadline: float, now_species: Collection[str] = ()) -> Dict[str, str]:
    """GenBank's organism per bare accession, from the card cache, then NCBI.

    The tip-record cache already holds one card per GenBank record the viewer
    has shown, and a record's organism does not change in any way that matters
    here, so a cached card of any age answers without a request. What NCBI is
    asked about is written back as a card, so the next job -- and this tree's
    own record cards -- find it there.

    The exception is ``now_species``: records MycoMap.org has a species for. A
    card that still says "Genus sp." is from before GenBank had one.
    """
    from app.services import tip_record_service
    from app.services.genbank_location_service import fetch_annotation_records

    organisms: Dict[str, str] = {}
    missing: List[str] = []
    for accession in accessions:
        try:
            card, fresh = tip_record_service.cache_read(f"gb:{accession}")
        except Exception:
            card, fresh = None, False
        organism = _card_organism(card)
        if organism and (accession not in now_species or _is_species(organism)):
            organisms[accession] = organism
        elif not (card is not None and fresh and card.get("status") == "not_found"):
            missing.append(accession)
    if not missing:
        return organisms
    for batch, records in fetch_annotation_records(missing, deadline=deadline):
        if records is None:
            continue
        returned = {str(key).upper().split(".", 1)[0] for key in records}
        for accession in batch:
            if accession not in returned:
                # NCBI has no such record: remember it, so the next tree with
                # this label does not ask again today.
                tip_record_service.cache_write(
                    tip_record_service._not_found_card(f"gb:{accession}"))
        for record in records.values():
            bare = str(record.get("accession") or "").upper().split(".", 1)[0]
            organism = _clean(record.get("organism"))
            if not bare or not organism or bare in organisms:
                continue
            organisms[bare] = organism
            try:
                tip_record_service.cache_write(
                    tip_record_service.genbank_card(bare, record, curated.get(bare, "")))
            except Exception:
                logger.info("event=mycomap_names.card_not_cached accession=%s", bare,
                            exc_info=True)
    return organisms


def apply_mycomap_names(fasta_text: str, sequence_metadata: Any = None) -> Dict[str, Any]:
    """Check every GenBank-accession header of ``fasta_text`` against MycoMap.org.

    Returns ``{"text", "header_map", "new_headers", "records", "renamed",
    "species_named", "checked", "answered", "unread"}``. ``header_map`` has one ``(before,
    after)`` pair per header and ``new_headers`` only the changed ones;
    ``records`` lists each tip whose label now reads MycoMap's name where
    GenBank's differs (``renamed_here`` says this call changed it). ``answered``
    is False when MycoMap.org gave no curated name at all -- an outage and "none
    of these is curated" look the same from here, and neither changes a tip.
    ``unread`` are accessions MycoMap named whose GenBank record could not be
    read. ``species_named`` counts the placeholders ("Amanita sp. PA-2022a") that
    gave way to GenBank's own species name. A lookup that fails leaves the text
    unchanged.
    """
    from app.services import blast_service, tip_record_service
    from app.services.sequence_dedup_service import _header_key, _metadata_lookup

    text = str(fasta_text or "")
    lines = text.splitlines(keepends=True)
    headers = [line[1:].strip() for line in lines if line.startswith(">")]
    result: Dict[str, Any] = {
        "text": text, "header_map": [(header, header) for header in headers],
        "records": [], "renamed": 0, "species_named": 0, "checked": 0, "answered": False,
        "new_headers": {}, "unread": [],
    }

    rows = [row for row in (sequence_metadata or []) if isinstance(row, dict)]
    positional, by_header = _metadata_lookup([{"name": header} for header in headers], rows)

    tips: List[Tuple[str, str, str]] = []
    seen_headers = set()
    for index, header in enumerate(headers):
        if header in seen_headers:
            continue
        seen_headers.add(header)
        metadata = rows[index] if positional else (by_header.get(_header_key(header)) or {})
        token, bare = leading_accession(header, metadata)
        if bare:
            tips.append((header, token, bare))
    accessions = list(dict.fromkeys(bare for _header, _token, bare in tips))
    if len(accessions) > MAX_ACCESSIONS:
        logger.info("event=mycomap_names.capped accessions=%s max=%s",
                    len(accessions), MAX_ACCESSIONS)
        accessions = accessions[:MAX_ACCESSIONS]
    if not accessions:
        return result
    result["checked"] = len(accessions)

    # One positional argument: tests/conftest.py replaces this with a stub.
    curated, uncurated = (
        {str(key).upper().split(".", 1)[0]: _clean(name)
         for key, name in names.items() if _clean(name)}
        for names in blast_service._mycomap_row_names(accessions)
    )
    # MycoMap.org's copy of GenBank's organism says which placeholders GenBank has
    # a species for by now, so only those records are looked up.
    placeholders = {
        bare for header, token, bare in tips
        if bare not in curated and name_placeholder(header, token, uncurated.get(bare))
    }
    if not curated and not placeholders:
        # No curated name among them, or MycoMap.org did not answer (it logs
        # that itself). Either way there is nothing to compare.
        logger.info("event=mycomap_names.applied checked=%s with_mycomap_name=0 "
                    "differing=0 renamed=0", len(accessions))
        return result
    result["answered"] = bool(curated)

    wanted = [accession for accession in accessions
              if accession in curated or accession in placeholders]
    organisms = genbank_organisms(
        wanted, curated, time.monotonic() + GENBANK_NAME_BUDGET_SECONDS, placeholders)
    unread = [accession for accession in wanted if accession not in organisms]
    result["unread"] = unread
    if unread:
        from app.services.log_context import log_degradation

        log_degradation(
            logger, "mycomap_names_unchecked",
            f"{len(unread)} GenBank tip(s) kept their label without being compared "
            "with MycoMap's name, because NCBI did not return their records in time.",
            first=unread[0],
        )

    new_headers: Dict[str, str] = {}
    for header, token, bare in tips:
        genbank_name = organisms.get(bare)
        mycomap_name = curated.get(bare)
        if bare in placeholders:
            card, _fresh = tip_record_service.cache_read(f"gb:{bare}")
            if genbank_name and _is_genbanks_placeholder(header, token, card):
                named = name_placeholder(header, token, genbank_name)
                if named:
                    new_headers[header] = named
                    result["species_named"] += 1
            continue
        if not genbank_name or not mycomap_name:
            continue
        new_header, carries = relabel(header, token, genbank_name, mycomap_name)
        if not carries:
            continue
        if new_header:
            new_headers[header] = new_header
        result["records"].append({
            "accession": bare,
            "genbank_name": genbank_name,
            "mycomap_name": mycomap_name,
            "label": new_header or header,
            "previous_label": header if new_header else "",
            "renamed_here": bool(new_header),
        })

    if new_headers:
        result["text"] = rename_headers_in_fasta(text, new_headers)
        result["header_map"] = [(header, new_headers.get(header, header)) for header in headers]
        result["renamed"] = len(new_headers) - result["species_named"]
        result["new_headers"] = new_headers
    logger.info(
        "event=mycomap_names.applied checked=%s with_mycomap_name=%s differing=%s renamed=%s "
        "species_named=%s",
        len(accessions), len(wanted) - len(placeholders), len(result["records"]),
        result["renamed"], result["species_named"],
    )
    return result


def rename_headers_in_fasta(fasta_text: str, new_headers: Dict[str, str]) -> str:
    """Rewrite exact header lines; everything else, line breaks included, is kept."""
    if not new_headers:
        return fasta_text
    lines = str(fasta_text or "").splitlines(keepends=True)
    for index, line in enumerate(lines):
        if not line.startswith(">"):
            continue
        stripped = line.rstrip("\r\n")
        replacement = new_headers.get(stripped[1:].strip())
        if replacement:
            lines[index] = f">{replacement}{line[len(stripped):]}"
    return "".join(lines)


def follow_renames_in_metadata(sequence_metadata: Any, new_headers: Dict[str, str]) -> int:
    """Point each renamed record's metadata row at its new header.

    The same bookkeeping the observation dedup does when it relabels a kept
    record: the row keeps the header it arrived under as ``raw_fasta_header``.
    """
    updated = 0
    for row in sequence_metadata or []:
        if not isinstance(row, dict):
            continue
        before = next(
            (str(row.get(key)).strip() for key in ("fasta_header", "name")
             if str(row.get(key) or "").strip() in new_headers), "")
        if not before:
            continue
        after = new_headers[before]
        row.setdefault("raw_fasta_header", before)
        for key in ("fasta_header", "name", "display_label", "pipeline_fasta_header"):
            if str(row.get(key) or "").strip() == before:
                row[key] = after
        updated += 1
    return updated


def record_name_details(job_params: Dict[str, Any], result: Dict[str, Any]) -> bool:
    """Store the differing names on ``job_params`` for the viewer. True if changed.

    A job's input is checked again whenever it is rebuilt, and by then a label
    this replaced reads MycoMap's name already, so the earlier pass's
    ``previous_label`` is carried over rather than lost. Nothing is touched
    when MycoMap.org did not answer: the stored list is still what happened.
    """
    if not result.get("answered"):
        return False
    stored = job_params.get(DETAILS_KEY)
    previous = {
        str(record.get("accession")): record
        for record in ((stored or {}).get("records") or []) if isinstance(record, dict)
    } if isinstance(stored, dict) else {}
    records = []
    for record in result.get("records") or []:
        record = dict(record)
        earlier = previous.get(record["accession"])
        if (earlier and not record["renamed_here"] and earlier.get("previous_label")
                and earlier.get("label") == record["label"]):
            record["previous_label"] = earlier["previous_label"]
            record["renamed_here"] = True
        records.append(record)
    # A tip whose GenBank record could not be read this time was not compared,
    # which is not the same as agreeing: keep what an earlier pass recorded for
    # it while that label is still in the input.
    current = {after for _before, after in result.get("header_map") or []}
    for accession in result.get("unread") or []:
        earlier = previous.get(accession)
        if earlier and earlier.get("label") in current:
            records.append(earlier)
    if not records and not stored:
        return False
    details = {"source": "MycoMap.org", "count": len(records), "records": records}
    if details == stored:
        return False
    job_params[DETAILS_KEY] = details
    return True
