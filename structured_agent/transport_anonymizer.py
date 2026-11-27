"""Reversible de-identification at the LLM transport boundary.

What is redacted (pure identifiers, zero audit-fidelity cost): municipality
names (filename, sheet names, free-text labels), person names (workbook
author metadata, Herr/Frau/erstellt-von cues), the consultancy letterhead,
email addresses and URLs, explicit address spans.
What is kept: all numeric values, all cell coordinates (A1, Anla!AQ27), and
all generic domain vocabulary (Personalkosten, AfA, RBW, Gebührenobergrenze…).

Detection is high-confidence pattern/position — never a municipality
dictionary, never a per-sheet branch, so a new town needs zero new code.
Capitalization alone is never a detector. Known limits: inflected forms
("Rangendinger Netz"), towns shorter than 4 letters, proper nouns with no
cue/filename/metadata/letterhead signal.

The map is built once per workbook (deterministic and idempotent), so
tokens are stable across the opening prompt and every tool result of a run.
"""
import os
import re
import zipfile

_LET = "A-Za-zÄÖÜäöüß"

# Generic domain vocabulary (lowercased). SAFELIST ONLY — protects semantics
# from over-redaction; never used to route or branch. Extend freely with
# GENERIC terms; municipality or person names must never be added here.
_DOMAIN_SAFELIST = {
    # topics / media
    "wasser", "abwasser", "wasserversorgung", "wasserwerk", "frischwasser",
    "schmutzwasser", "niederschlagswasser", "bauwasser", "bestattung",
    "friedhof", "kita", "kindergarten", "unterkunft", "obdach",
    # calculation vocabulary
    "kalkulation", "gebührenkalkulation", "gebühr", "gebühren", "grundgebühr",
    "verbrauchsgebühr", "bauwassergebühr", "benutzungsgebühr", "beitrag",
    "kosten", "personalkosten", "sachkosten", "betriebskosten", "aufwand",
    "ertrag", "erlös", "umlage", "steuer", "steuern", "abgabe", "abgaben",
    "zins", "zinsen", "kalkzins", "abschreibung", "abschreibungen", "afa",
    "restbuchwert", "buchwert", "anschaffungskosten", "herstellungskosten",
    "überdeckung", "unterdeckung", "deckung", "ausgleich", "rücklage",
    "entnahme", "zuführung", "auflösung", "ergebnis", "summe", "gesamt",
    "zwischensumme", "obergrenze", "gebührenobergrenze",
    # register / asset vocabulary
    "anla", "anlage", "anlagen", "anlagenachweis", "anlagevermögen",
    "zugang", "abgang", "vortrag", "bestand", "anfangsbestand", "endbestand",
    "leitungsnetz", "hochbehälter", "tiefbrunnen", "wasserleitung",
    # sheet/structure vocabulary
    "titel", "text", "textteil", "tabelle", "blatt", "deckblatt", "sheet",
    "stand", "angabe", "angaben",
    "inhaltsverzeichnis", "inhaltsverz", "allgemein", "allgem", "kontrolle",
    "bemessungseinheiten", "eingabefenster", "anleitung", "hinweise",
    "übersicht", "nachweis", "bericht", "erläuterung", "erläuterungen",
    "haushalt", "konto", "konten", "plan", "ansatz", "rechnung",
    # common abbreviations that are domain jargon, not identifiers
    "gbk", "guv", "ver", "verre", "grdgeb", "ahk", "rbw", "ewb", "bab",
    "kag", "eigenbetrieb", "kämmerei", "gemeinderat",
    # administrative cue words are generic themselves
    "gemeinde", "stadt", "markt", "ortsgemeinde", "samtgemeinde",
    "verbandsgemeinde", "zweckverband", "gemeindewerke", "stadtwerke",
    "gesellschaft", "firma", "herr", "herrn", "frau",
    # months
    "januar", "februar", "märz", "april", "mai", "juni", "juli", "august",
    "september", "oktober", "november", "dezember",
}

# German compounds: a token ENDING in one of these generic stems is domain
# vocabulary ("Bauwassergebühr", "Unterhaltungskosten"). Deliberately excludes
# common town-name suffixes (-ingen, -hausen, -heim, -berg, -burg, -dorf,
# -stadt) so municipalities are never absorbed by this rule.
_DOMAIN_SUFFIXES = ("gebühr", "gebühren", "kosten", "kalkulation", "nachweis",
                    "versorgung", "einheiten", "wasser", "zins", "zinsen",
                    "abschreibung", "rechnung", "verzeichnis", "kontrolle",
                    "ausgleich", "ergebnis", "bestand", "vortrag", "umlage",
                    "erstattung", "vergütung", "entgelt")

_MUNI_CUES = ("Gemeinde", "Stadt", "Markt", "Ortsgemeinde", "Samtgemeinde",
              "Verbandsgemeinde", "Zweckverband", "Gemeindewerke",
              "Stadtwerke", "Wasserversorgung", "Abwasserzweckverband")
_PERSON_CUES = ("Herrn", "Herr", "Frau", "gez\\.", "erstellt\\s+von",
                "bearbeitet\\s+von", "aufgestellt\\s+von", "geprüft\\s+von",
                "Sachbearbeiterin", "Sachbearbeiter")
_ORG_CUES = ("Firma", "Fa\\.", "Ingenieurbüro", "Büro")

_LOW = "a-zäöüß"
_TITLE_WORD = "[A-ZÄÖÜ][%s]{2,}(?:-[A-ZÄÖÜ][%s]{2,})*" % (_LOW, _LOW)

_MUNI_CUE_RE = re.compile(
    r"(?:%s)\s+(%s(?:\s+%s)?)" % ("|".join(_MUNI_CUES), _TITLE_WORD, _TITLE_WORD))
_PERSON_CUE_RE = re.compile(
    r"(?:%s)\s+(%s(?:\s+%s)?)" % ("|".join(_PERSON_CUES), _TITLE_WORD, _TITLE_WORD))
_ORG_CUE_RE = re.compile(
    r"(?:%s)\s+(%s(?:\s+%s)?)" % ("|".join(_ORG_CUES), _TITLE_WORD, _TITLE_WORD))

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+")

# street word + house number ("Hauptstraße 12"); a bare word + number
# ("Spielplatz 3") is deliberately not matched
_ADDR_RE = re.compile(
    r"[A-ZÄÖÜ][%s]+(?:-[A-ZÄÖÜ]?[%s]+)*"
    r"(?:stra(?:ß|ss)e|weg|gasse|allee)\s+\d{1,4}\s?[a-z]?\b" % (_LOW, _LOW))
# 5-digit postcode + Title-case town — trusted ONLY inside a string that also
# contains a street span (a real address line), never on its own.
_PLZ_CITY_RE = re.compile(r"\b\d{5}\s+(%s)" % _TITLE_WORD)

# External workbook references inside formula strings: '[27]Steinig
# aktiviert'!B5 / [Budget2026.xlsx]Blatt!A1.
_EXTREF_RE = re.compile(r"'?\[([^\]]{1,80})\]([^'!\[\]]{0,60}?)'?\s*!")

_SPLIT_RE = re.compile(r"[^%s]+" % _LET)          # split on any non-letter
_COORD_RE = re.compile(r"^[A-Z]{1,3}[0-9]+$")

# Transliteration used to recognize slugged identifier variants.
_SLUG_TRANSLATION = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _is_domain_word(token):
    low = token.lower()
    return low in _DOMAIN_SAFELIST or any(low.endswith(s) for s in _DOMAIN_SUFFIXES)


def _is_identifier_token(token):
    """Strict proper-noun shape: Title-case alphabetic, >= 4 letters, not a
    coordinate, not domain vocabulary. ALLCAPS (GBK) and CamelCase (KalkZins)
    are structurally excluded — German proper nouns are Title-case."""
    if len(token) < 4 or _COORD_RE.match(token):
        return False
    if not (token[0].isupper() and token[1:].islower() and token.isalpha()):
        return False
    return not _is_domain_word(token)


def _muni_suffix(n):
    """0 -> A, 1 -> B, …, 25 -> Z, 26 -> AA (Excel-column style)."""
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _read_metadata(xlsx_path):
    """author / lastModifiedBy / company from the xlsx zip. {} on any failure
    (missing file, legacy .xls, no docProps) — metadata is a best-effort
    identifier source, never a requirement."""
    out = {}
    try:
        with zipfile.ZipFile(xlsx_path) as z:
            names = set(z.namelist())
            if "docProps/core.xml" in names:
                core = z.read("docProps/core.xml").decode("utf-8", "replace")
                for field, tag in (("creator", "dc:creator"),
                                   ("lastModifiedBy", "cp:lastModifiedBy")):
                    m = re.search(r"<%s[^>]*>(.*?)</%s>" % (tag, tag), core, re.S)
                    if m and m.group(1).strip():
                        out[field] = m.group(1).strip()
            if "docProps/app.xml" in names:
                app = z.read("docProps/app.xml").decode("utf-8", "replace")
                m = re.search(r"<Company[^>]*>(.*?)</Company>", app, re.S)
                if m and m.group(1).strip():
                    out["company"] = m.group(1).strip()
    except (OSError, zipfile.BadZipFile, KeyError):
        return {}
    return out


def _column_letter(index):
    """1 -> A, 27 -> AA (no openpyxl dependency in this module)."""
    s = ""
    while index:
        index, r = divmod(index - 1, 26)
        s = chr(65 + r) + s
    return s


def wb_view_from_sheet_data(data):
    """Adapt a structured_agent.sheet_json.load_workbook_data dict (cells
    keyed by (row, col) with value/formula) to the map-builder's view:
    {"path", "sheets": {name: {"cells": {"A1": {"v", "f"}}}}, "defined_names"}."""
    sheets = {}
    for name, sheet in (data.get("sheets") or {}).items():
        cells = {}
        for key, cell in (sheet.get("cells") or {}).items():
            row, col = key
            cells["%s%d" % (_column_letter(col), row)] = {
                "v": cell.get("value"), "f": cell.get("formula")}
        sheets[name] = {"cells": cells}
    # sheet_json returns defined names as [{"name", "scope", "target"}, ...];
    # the map-builder's string pool expects {name: target}
    defined = {}
    for item in data.get("defined_names") or []:
        if isinstance(item, dict):
            defined[str(item.get("name"))] = str(item.get("target"))
    return {
        "path": data.get("path") or "",
        "sheets": sheets,
        "defined_names": defined,
    }


class Anonymizer:
    """Reversible real<->token map, built once per workbook. redact():
    real identifiers -> stable sentinel tokens; a distinct casing/spelling
    variant of the same identifier gets its own token, so restore(redact(x))
    == x exactly. Coordinates and numbers pass through untouched.
    redact_obj()/restore_obj() walk dict/list/str recursively, building new
    structures rather than mutating the input."""

    def __init__(self):
        self.real_to_token = {}
        self.token_to_real = {}
        self._counters = {"MUNI": 0, "PERSON": 0, "ORG": 0, "ADDR": 0,
                          "NET": 0}
        self._variant_counts = {}
        self._redact_re = None
        self._restore_re = None

    @property
    def mapping(self):
        return dict(self.real_to_token)

    # ------------------------------------------------------------- building

    def _add(self, real, kind):
        real = (real or "").strip()
        if len(real) < 3 or real.isdigit() or _is_domain_word(real):
            return None
        if real in self.real_to_token:
            return self.real_to_token[real]
        if kind == "MUNI":
            token = "__MUNI_%s__" % _muni_suffix(self._counters["MUNI"])
        else:
            token = "__%s_%d__" % (kind, self._counters[kind] + 1)
        self._counters[kind] += 1
        self.real_to_token[real] = token
        self.token_to_real[token] = real
        return token

    def _add_name_tokens(self, text, kind):
        """Whole string first (longest-first replacement wins), then each
        proper-noun-shaped token, so 'Sabine Reichert' AND a lone 'Reichert'
        both redact."""
        text = (text or "").strip()
        if not text:
            return
        tokens = [t for t in _SPLIT_RE.split(text) if t]
        proper = [t for t in tokens if len(t) >= 3 and t.isalpha()
                  and (t[1:].islower() and t[0].isupper() or t.isupper())
                  and not _is_domain_word(t)]
        if len(tokens) > 1:
            self._add(text, kind)
        for t in proper:
            self._add(t, kind)
        if len(tokens) == 1 and not proper:
            # single odd form (e.g. lowercase author login): keep the exact
            # string as an identifier anyway — it IS metadata identity.
            self._add(text, kind)

    def _stem_tokens(self, name):
        """Municipality candidates from a filename/sheet-name stem."""
        stem = re.sub(r"\.(xlsx?|xlsm)$", "", os.path.basename(str(name)),
                      flags=re.I)
        return [t for t in _SPLIT_RE.split(stem) if _is_identifier_token(t)]

    def _string_pool(self, wb, xlsx_path, metadata):
        pool = []
        if xlsx_path:
            pool.append(os.path.basename(str(xlsx_path)))
        for sheet_name, sheet in (wb.get("sheets") or {}).items():
            pool.append(sheet_name)
            cells = sheet.get("cells") or {}
            for coord in sorted(cells):
                v = cells[coord].get("v")
                if isinstance(v, str) and v.strip():
                    pool.append(v)
        for k, v in (wb.get("defined_names") or {}).items():
            pool.append(str(k))
            pool.append(str(v))
        pool.extend(metadata.values())
        return pool

    def _letterhead_strings(self, wb):
        """Identical short digit-free strings recurring in rows 1-2 of
        3+ sheets = letterhead/footer signature."""
        counts = {}
        for sheet in (wb.get("sheets") or {}).values():
            seen = set()
            for coord, cell in (sheet.get("cells") or {}).items():
                m = re.fullmatch(r"[A-Z]{1,3}([0-9]+)", coord)
                if not m or int(m.group(1)) > 2:
                    continue
                v = cell.get("v")
                if not isinstance(v, str):
                    continue
                s = v.strip()
                if 4 <= len(s) <= 48 and "#" not in s and \
                        not any(ch.isdigit() for ch in s):
                    seen.add(s)
            for s in seen:
                counts[s] = counts.get(s, 0) + 1
        out = []
        for s in sorted(counts):
            if counts[s] < 3:
                continue
            first = s.split()[0]
            if any(first == cue for cue in _MUNI_CUES):
                continue
            tokens = [t for t in _SPLIT_RE.split(s) if t]
            if all(_is_domain_word(t) or t.islower() or len(t) < 3
                   for t in tokens):
                continue
            out.append(s)
        return out

    def _add_variant(self, base_token, form):
        if form in self.real_to_token:
            return
        n = self._variant_counts.get(base_token, 1) + 1
        self._variant_counts[base_token] = n
        token = "%s_V%d__" % (base_token[:-2], n)
        self.real_to_token[form] = token
        self.token_to_real[token] = form

    def _add_case_variants(self, pool):
        """Each distinct casing of a mapped identifier gets its own token,
        so redact/restore stay exact case-sensitive bijections."""
        bases = [(real, tok) for real, tok in sorted(
            self.real_to_token.items(), key=lambda kv: kv[1])]
        for real, base_token in bases:
            if re.search(r"_V\d+__$", base_token):
                continue           # never derive variants of variants
            pattern = re.compile(
                "(?<![%s])%s(?![%s])" % (_LET, re.escape(real), _LET), re.I)
            found = []
            for text in pool:
                for m in pattern.finditer(text):
                    form = m.group(0)
                    if form != real and form not in self.real_to_token and \
                            form not in found:
                        found.append(form)
            for form in found:
                self._add_variant(base_token, form)

    def add_slug_variants(self):
        """Maps the lowercase and slug-transliterated form of every MUNI
        identifier, so IDs built by a slug pipeline (casefold +
        ä->ae/ö->oe/ü->ue/ß->ss) never keep the municipality readable."""
        bases = [(real, tok) for real, tok in sorted(
            self.real_to_token.items(), key=lambda kv: kv[1])
            if tok.startswith("__MUNI_") and not re.search(r"_V\d+__$", tok)]
        for real, base_token in bases:
            lowered = real.casefold()
            slugged = lowered.translate(_SLUG_TRANSLATION)
            for form in dict.fromkeys([lowered, slugged]):
                if form != real:
                    self._add_variant(base_token, form)

    def build_map(self, wb, xlsx_path="", extra_identifiers=None):
        """Scan the workbook and assign stable tokens. Deterministic and
        idempotent: calling it again with the same inputs changes nothing.
        Returns self for chaining."""
        xlsx_path = xlsx_path or wb.get("path") or ""
        metadata = _read_metadata(xlsx_path) if xlsx_path else {}
        pool = self._string_pool(wb, xlsx_path, metadata)

        # 1. municipality: filename stem, then sheet names
        if xlsx_path:
            for t in self._stem_tokens(xlsx_path):
                self._add(t, "MUNI")
        for sheet_name in (wb.get("sheets") or {}):
            for t in self._stem_tokens(sheet_name):
                self._add(t, "MUNI")
        # 2. municipality label cues ("Gemeinde X", "Wasserversorgung X")
        for text in pool:
            for m in _MUNI_CUE_RE.finditer(text):
                for t in _SPLIT_RE.split(m.group(1)):
                    if _is_identifier_token(t):
                        self._add(t, "MUNI")
        # 3. persons: metadata, then label cues
        for field in ("creator", "lastModifiedBy"):
            if metadata.get(field):
                self._add_name_tokens(metadata[field], "PERSON")
        for text in pool:
            for m in _PERSON_CUE_RE.finditer(text):
                for t in _SPLIT_RE.split(m.group(1)):
                    if len(t) >= 3 and t[0].isupper() and t[1:].islower() \
                            and t.isalpha() and not _is_domain_word(t):
                        self._add(t, "PERSON")
        # 4. organisations: company metadata, letterhead, org cues, caller-
        #    supplied known identifiers (e.g. the operating firm's own name)
        if metadata.get("company"):
            self._add_name_tokens(metadata["company"], "ORG")
        for s in self._letterhead_strings(wb):
            self._add(s, "ORG")
            self._add_name_tokens(s, "ORG")
        for text in pool:
            for m in _ORG_CUE_RE.finditer(text):
                for t in _SPLIT_RE.split(m.group(1)):
                    if _is_identifier_token(t):
                        self._add(t, "ORG")
        for ident in extra_identifiers or []:
            self._add_name_tokens(str(ident), "ORG")
        # 5. emails / URLs anywhere in the workbook
        for text in pool:
            for m in _EMAIL_RE.finditer(text):
                self._add(m.group(0), "NET")
            for m in _URL_RE.finditer(text):
                self._add(m.group(0).rstrip(".,;"), "NET")
        # 6. explicit address spans; a postcode+town is trusted only inside
        #    the SAME string as a street span (a real address line)
        for text in pool:
            addr_spans = [m.group(0) for m in _ADDR_RE.finditer(text)]
            for span in addr_spans:
                self._add(span, "ADDR")
            if addr_spans:
                for m in _PLZ_CITY_RE.finditer(text):
                    city_tokens = [t for t in _SPLIT_RE.split(m.group(1))
                                   if _is_identifier_token(t)]
                    if city_tokens:
                        self._add(m.group(0), "ADDR")
                    for t in city_tokens:
                        self._add(t, "MUNI")
        # 7. external workbook references inside formula strings — these can
        #    surface in formula evidence
        for sheet in (wb.get("sheets") or {}).values():
            for cell in (sheet.get("cells") or {}).values():
                f = cell.get("f")
                if not isinstance(f, str) or "[" not in f:
                    continue
                for m in _EXTREF_RE.finditer(f):
                    bracket, linked_sheet = m.group(1), m.group(2)
                    if re.search(r"\.xls", bracket, re.I):
                        for t in self._stem_tokens(bracket):
                            self._add(t, "MUNI")
                    for t in _SPLIT_RE.split(linked_sheet or ""):
                        if _is_identifier_token(t):
                            self._add(t, "MUNI")
        # 8. distinct casings of every mapped form ("HEYDER" vs "Heyder"),
        #    then the slug/lowercase forms used by generated IDs
        self._add_case_variants(pool)
        self.add_slug_variants()
        self._compile()
        return self

    def _compile(self):
        if not self.real_to_token:
            self._redact_re = self._restore_re = None
            return
        # longest spans first, letter-boundary-guarded, so overlapping names
        # ('Sabine Reichert' vs 'Reichert') and names inside compounds stay
        # exact; sentinel tokens self-delimit, so restore needs no boundaries
        reals = sorted(self.real_to_token, key=len, reverse=True)
        self._redact_re = re.compile("|".join(
            "(?<![%s])%s(?![%s])" % (_LET, re.escape(r), _LET) for r in reals))
        tokens = sorted(self.token_to_real, key=len, reverse=True)
        self._restore_re = re.compile("|".join(re.escape(t) for t in tokens))

    # ----------------------------------------------------------- transforms

    def redact(self, text):
        if self._redact_re is None or not isinstance(text, str):
            return text
        return self._redact_re.sub(lambda m: self.real_to_token[m.group(0)], text)

    def leaked_forms(self, text):
        """Real identifier forms still present in `text` (meant to be
        already-redacted output) — reuses `_redact_re`, the same
        letter-boundary-guarded pattern `redact()` matches against, so
        "leaked" means exactly what redact() would have caught. A bare
        substring check would false-positive on a mapped identifier that
        is a literal prefix of a different, legitimately unredacted
        string (e.g. "Grundgeb" inside "Grundgebühr")."""
        if self._redact_re is None or not isinstance(text, str):
            return []
        return sorted(set(self._redact_re.findall(text)))

    def restore(self, text):
        if self._restore_re is None or not isinstance(text, str):
            return text
        return self._restore_re.sub(lambda m: self.token_to_real[m.group(0)], text)

    def _walk(self, obj, fn):
        if isinstance(obj, str):
            return fn(obj)
        if isinstance(obj, list):
            return [self._walk(x, fn) for x in obj]
        if isinstance(obj, tuple):
            return tuple(self._walk(x, fn) for x in obj)
        if isinstance(obj, dict):
            return {self._walk(k, fn): self._walk(v, fn)
                    for k, v in obj.items()}
        return obj                     # numbers, bools, None: never touched

    def redact_obj(self, obj):
        """Recursively redact every string in a JSON-like structure (the whole
        outgoing API payload: prompt, tool schemas, tool-result messages)."""
        return self._walk(obj, self.redact)

    def restore_obj(self, obj):
        """Recursively restore every string (parsed tool-call arguments) so
        tools and the verifier operate on the REAL workbook."""
        return self._walk(obj, self.restore)


def build_for_workbook(path, sheet_data=None, extra_identifiers=None):
    """Convenience: build the transport map for one workbook path, loading
    the sheet_json view when the caller has not already."""
    if sheet_data is None:
        try:
            from structured_agent import sheet_json
        except ImportError:
            import sheet_json
        sheet_data = sheet_json.load_workbook_data(str(path))
    wb = wb_view_from_sheet_data(sheet_data)
    return Anonymizer().build_map(wb, xlsx_path=str(path),
                                  extra_identifiers=extra_identifiers)
