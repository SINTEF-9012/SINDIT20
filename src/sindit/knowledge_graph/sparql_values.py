"""Turn request values into safe SPARQL terms.

Every value that is placed into a SPARQL template goes through one of these
helpers, never through plain string formatting:

- :func:`sparql_iri` checks that a value is an absolute IRI that cannot leave
  its ``<...>`` brackets and returns the bracketed IRI;
- :func:`sparql_literal` returns a double-quoted string literal escaped as
  SPARQL 1.1 requires (``STRING_LITERAL2`` with ``ECHAR`` escapes), optionally
  with a datatype IRI or a language tag;
- :func:`sparql_int` returns a non-negative integer for OFFSET/LIMIT;
- :func:`fill_template` puts the resulting terms into a query template in one
  pass, so text inserted for one placeholder is never scanned for another.

:class:`SearchOperator` is the fixed set of comparisons that advanced search
accepts in place of a free-form FILTER expression.
"""

import re
from enum import Enum

from rdflib import XSD

# SPARQL 1.1 IRIREF: '<' ([^<>"{}|^`\]-[#x00-#x20])* '>'
_IRI_FORBIDDEN = frozenset('<>"{}|^`\\')
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_INTEGER = re.compile(r"[0-9]+", re.ASCII)
_DECIMAL = re.compile(r"[0-9]*\.[0-9]+", re.ASCII)
_LANG_TAG = re.compile(r"[A-Za-z]+(?:-[A-Za-z0-9]+)*", re.ASCII)
_LITERAL_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\b": "\\b",
    "\f": "\\f",
}
_PLACEHOLDER = re.compile(r"\[([A-Za-z_]+)\]")


class InvalidSparqlValue(ValueError):
    """A value cannot be placed into a SPARQL query safely."""


def fill_template(template: str, **terms) -> str:
    """Replace each ``[name]`` placeholder in ``template`` with ``terms[name]``.

    The terms must already be safe SPARQL (built with the helpers in this
    module). Placeholders without a term are left as they are. All
    placeholders are replaced in one pass, so a term that happens to contain
    ``[other]`` is not changed afterwards.
    """

    def replace(match):
        name = match.group(1)
        return str(terms[name]) if name in terms else match.group(0)

    return _PLACEHOLDER.sub(replace, template)


def sparql_iri(value) -> str:
    """Return ``<value>`` after checking that ``value`` is a safe absolute IRI.

    Rejects values that are not strings, have no scheme, or contain whitespace,
    control characters or any of ``<>"{}|^`\\``.
    """
    if not isinstance(value, str):
        raise InvalidSparqlValue(f"Not an IRI: {value!r}")
    if not _SCHEME.match(value):
        raise InvalidSparqlValue(f"Not an absolute IRI: {value!r}")
    for ch in value:
        if ch in _IRI_FORBIDDEN or ord(ch) <= 0x20 or ch.isspace():
            raise InvalidSparqlValue(f"Character {ch!r} is not allowed in an IRI")
    return f"<{value}>"


def sparql_literal(value, datatype=None, lang: str = None) -> str:
    """Return ``value`` as an escaped SPARQL string literal.

    ``datatype`` (an IRI) adds ``^^<datatype>``; ``lang`` adds ``@lang``.
    """
    if not isinstance(value, str):
        raise InvalidSparqlValue(f"Not a string: {value!r}")
    if datatype is not None and lang is not None:
        raise InvalidSparqlValue("A literal has either a datatype or a language")
    text = "".join(_LITERAL_ESCAPES.get(ch, ch) for ch in value)
    term = f'"{text}"'
    if datatype is not None:
        term += "^^" + sparql_iri(str(datatype))
    elif lang is not None:
        if not _LANG_TAG.fullmatch(lang):
            raise InvalidSparqlValue(f"Not a language tag: {lang!r}")
        term += "@" + lang
    return term


def sparql_int(value) -> str:
    """Return a non-negative integer (for OFFSET and LIMIT) as text."""
    if isinstance(value, str) and _INTEGER.fullmatch(value):
        return str(int(value))
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(value)
    raise InvalidSparqlValue(f"Not a non-negative integer: {value!r}")


# A value written in SPARQL literal syntax, as the advanced-search docs allow:
# "7.847"^^xsd:float, "text"@en, "text"^^<http://...>, 'text'
_TYPED_VALUE = re.compile(
    r"""(?P<q>["'])(?P<text>.*)(?P=q)
        (?:\^\^(?:xsd:(?P<xsd>[A-Za-z]+)|<(?P<iri>[^>]*)>)
           |@(?P<lang>[A-Za-z]+(?:-[A-Za-z0-9]+)*))?""",
    re.DOTALL | re.VERBOSE,
)


def sparql_value(value: str, is_uri: bool = False) -> str:
    """Return a search value as one safe SPARQL term.

    - ``is_uri``: the value is an IRI;
    - ``"text"^^xsd:type``, ``"text"^^<iri>``, ``"text"@lang`` or a quoted
      ``"text"``/``'text'``: a literal with that datatype or language (the text
      between the quotes is taken as is);
    - digits, optionally with one decimal point: ``xsd:integer`` or
      ``xsd:decimal``;
    - anything else: a plain string literal.
    """
    if is_uri:
        return sparql_iri(value)
    typed = _TYPED_VALUE.fullmatch(value)
    if typed:
        if typed["xsd"]:
            return sparql_literal(typed["text"], datatype=str(XSD) + typed["xsd"])
        if typed["iri"] is not None:
            return sparql_literal(typed["text"], datatype=typed["iri"])
        if typed["lang"]:
            return sparql_literal(typed["text"], lang=typed["lang"])
        return sparql_literal(typed["text"])
    if _INTEGER.fullmatch(value):
        return sparql_literal(value, datatype=XSD.integer)
    if _DECIMAL.fullmatch(value):
        return sparql_literal(value, datatype=XSD.decimal)
    return sparql_literal(value)


class SearchOperator(str, Enum):
    """Comparisons advanced search applies between a node's value and the
    search value."""

    eq = "eq"
    ne = "ne"
    lt = "lt"
    le = "le"
    gt = "gt"
    ge = "ge"
    contains = "contains"
    starts_with = "starts_with"
    ends_with = "ends_with"


_COMPARISONS = {
    SearchOperator.eq: "=",
    SearchOperator.ne: "!=",
    SearchOperator.lt: "<",
    SearchOperator.le: "<=",
    SearchOperator.gt: ">",
    SearchOperator.ge: ">=",
}
_STRING_FUNCTIONS = {
    SearchOperator.contains: "CONTAINS",
    SearchOperator.starts_with: "STRSTARTS",
    SearchOperator.ends_with: "STRENDS",
}


def sparql_filter(
    variable: str, operator, value: str, is_value_uri: bool = False
) -> str:
    """Return ``FILTER(...)`` comparing ``?variable`` with ``value``.

    Comparisons use the typed term from :func:`sparql_value`; the string
    operators compare the variable's string form with ``value`` as plain text.
    """
    try:
        operator = SearchOperator(operator)
    except ValueError:
        allowed = ", ".join(op.value for op in SearchOperator)
        raise InvalidSparqlValue(
            f"Unknown operator {operator!r}; allowed: {allowed}"
        ) from None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
        raise InvalidSparqlValue(f"Not a variable name: {variable!r}")
    if operator in _COMPARISONS:
        term = sparql_value(value, is_uri=is_value_uri)
        return f"FILTER(?{variable} {_COMPARISONS[operator]} {term})"
    function = _STRING_FUNCTIONS[operator]
    return f"FILTER({function}(STR(?{variable}), {sparql_literal(value)}))"
