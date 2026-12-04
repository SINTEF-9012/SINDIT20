"""Turn request values into safe SPARQL terms.

Every value that is placed into a SPARQL template goes through one of these
helpers, never through plain string formatting:

- :func:`sparql_iri` checks that a value is an absolute IRI that cannot leave
  its ``<...>`` brackets and returns the bracketed IRI;
- :func:`sparql_literal` returns a double-quoted string literal escaped as
  SPARQL 1.1 requires (``STRING_LITERAL2`` with ``ECHAR`` escapes), optionally
  with a datatype IRI or a language tag;
- :func:`sparql_triples` writes an rdflib graph as SPARQL triples for INSERT
  and DELETE data, checking every IRI and escaping every literal;
- :func:`sparql_int` returns a non-negative integer for OFFSET/LIMIT;
- :func:`fill_template` puts the resulting terms into a query template in one
  pass, so text inserted for one placeholder is never scanned for another.

:class:`SearchOperator` is the fixed set of comparisons that advanced search
accepts in place of a free-form FILTER expression.
"""

import ipaddress
import re
import unicodedata
from enum import Enum

from rdflib import XSD, BNode, Literal, URIRef

# SPARQL 1.1 IRIREF: '<' ([^<>"{}|^`\]-[#x00-#x20])* '>'
_IRI_FORBIDDEN = frozenset('<>"{}|^`\\')
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
# RFC 3986 appendix B: scheme, authority, path, query, fragment
_IRI_PARTS = re.compile(r"([^:/?#]+):(?://([^/?#]*))?([^?#]*)(?:\?[^#]*)?(?:#.*)?")
_PORT = re.compile(r"[0-9]*", re.ASCII)
_IP_FUTURE = re.compile(r"[vV][0-9A-Fa-f]+\.[A-Za-z0-9\-._~!$&'()*+,;=:]+", re.ASCII)
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_BNODE_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.\-]*[A-Za-z0-9_\-])?", re.ASCII)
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

    Error messages never repeat the IRI: it may carry user information
    (``user:password@host``) and messages end up in logs and responses.

    Rejects values that are not strings, have no scheme, contain whitespace,
    control characters (including DEL and C1), surrogates or any of
    ``<>"{}|^`\\``, or have a ``%`` not followed by two hex digits. Other
    Unicode characters are allowed, as in IRIs (RFC 3987).
    """
    if not isinstance(value, str):
        raise InvalidSparqlValue(f"Not an IRI: a {type(value).__name__}")
    if not _SCHEME.match(value):
        raise InvalidSparqlValue("Not an absolute IRI (no scheme)")
    for ch in value:
        if (
            ch in _IRI_FORBIDDEN
            or ch.isspace()
            or unicodedata.category(ch) in ("Cc", "Cs")
        ):
            raise InvalidSparqlValue(f"Character {ch!r} is not allowed in an IRI")
    if _BAD_PERCENT.search(value):
        raise InvalidSparqlValue("Malformed percent escape in IRI")
    _check_authority(value)
    return f"<{value}>"


def _check_authority(value: str):
    """At most one ``@`` in the authority, brackets only around an IP literal
    (IPv6 or IPvFuture) host, and a port is digits (RFC 3986)."""
    authority = _IRI_PARTS.fullmatch(value).group(2)
    rest = value
    if authority:
        if authority.count("@") > 1:
            raise InvalidSparqlValue("More than one '@' in IRI authority")
        host_port = authority.rpartition("@")[2]
        if host_port.startswith("["):
            host, closed, port = host_port[1:].partition("]")
            if not _IP_FUTURE.fullmatch(host):
                try:
                    ipaddress.IPv6Address(host)
                except ValueError:
                    raise InvalidSparqlValue("Not an IP literal host in IRI") from None
            if not closed or (port and not port.startswith(":")):
                raise InvalidSparqlValue("Malformed host in IRI")
            port = port[1:]
            rest = value.replace(host_port, "", 1)
        else:
            port = host_port.partition(":")[2]
        if not _PORT.fullmatch(port):
            raise InvalidSparqlValue("Malformed port in IRI")
    if "[" in rest or "]" in rest:
        raise InvalidSparqlValue("Brackets outside an IP literal host in IRI")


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


def sparql_term(node) -> str:
    """Return an rdflib IRI, blank node or literal as one SPARQL term."""
    if isinstance(node, URIRef):
        return sparql_iri(str(node))
    if isinstance(node, BNode):
        if not _BNODE_LABEL.fullmatch(str(node)):
            raise InvalidSparqlValue(f"Not a blank node label: {str(node)!r}")
        return f"_:{node}"
    if isinstance(node, Literal):
        if node.language:
            return sparql_literal(str(node), lang=node.language)
        return sparql_literal(str(node), datatype=node.datatype)
    raise InvalidSparqlValue(f"Not an RDF term: {node!r}")


def sparql_triples(graph) -> str:
    """Return the triples of ``graph`` as SPARQL, one ``s p o .`` per line.

    Used for INSERT DATA and DELETE data in place of a Turtle serialization,
    so no prefixes are needed and no data text can end up outside its term.
    """
    return "\n".join(
        f"{sparql_term(s)} {sparql_term(p)} {sparql_term(o)} ."
        for s, p, o in sorted(graph)
    )


def sparql_int(value) -> str:
    """Return a non-negative integer (for OFFSET and LIMIT) as text."""
    if isinstance(value, str) and _INTEGER.fullmatch(value):
        return str(int(value))
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(value)
    raise InvalidSparqlValue(f"Not a non-negative integer: {value!r}")


# A value written in SPARQL literal syntax, as the advanced-search docs allow:
# "7.847"^^xsd:float, "text"@en, "text"^^<http://...>, 'text'. The text between
# the quotes may contain the SPARQL escapes \t \b \n \r \f \" \' \\ \uXXXX
# \UXXXXXXXX and no unescaped quote of the same kind or backslash.
_ESCAPE = r"""\\(?:[tbnrf"'\\]|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8})"""
_TYPED_VALUE = re.compile(
    r"""(?:"(?P<dq>(?:[^"\\]|ESC)*)"|'(?P<sq>(?:[^'\\]|ESC)*)')""".replace(
        "ESC", _ESCAPE
    )
    + r"""
        (?:\^\^(?:xsd:(?P<xsd>[A-Za-z]+)|<(?P<iri>[^>]*)>)
           |@(?P<lang>[A-Za-z]+(?:-[A-Za-z0-9]+)*))?""",
    re.DOTALL | re.VERBOSE,
)
_ESCAPE_RE = re.compile(_ESCAPE)
_ECHAR_VALUES = {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f"}


def _decode_escape(match) -> str:
    escape = match.group(0)[1:]
    if escape[0] in "uU":
        code = int(escape[1:], 16)
        if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            raise InvalidSparqlValue(f"Not a Unicode character: \\{escape}")
        return chr(code)
    return _ECHAR_VALUES.get(escape, escape)


def _decode_echar(text: str) -> str:
    """Decode SPARQL string escapes, including \\uXXXX and \\UXXXXXXXX."""
    return _ESCAPE_RE.sub(_decode_escape, text)


def sparql_value(value: str, is_uri: bool = False) -> str:
    """Return a search value as one safe SPARQL term.

    - ``is_uri``: the value is an IRI;
    - ``"text"^^xsd:type``, ``"text"^^<iri>``, ``"text"@lang`` or a quoted
      ``"text"``/``'text'``: a literal with that datatype or language; SPARQL
      escapes in the text (``\\"``, ``\\n``, ...) are decoded first;
    - digits, optionally with one decimal point: ``xsd:integer`` or
      ``xsd:decimal``;
    - anything else: a plain string literal.
    """
    if is_uri:
        return sparql_iri(value)
    typed = _TYPED_VALUE.fullmatch(value)
    if typed:
        quoted = typed["dq"] if typed["dq"] is not None else typed["sq"]
        text = _decode_echar(quoted)
        if typed["xsd"]:
            return sparql_literal(text, datatype=str(XSD) + typed["xsd"])
        if typed["iri"] is not None:
            return sparql_literal(text, datatype=typed["iri"])
        if typed["lang"]:
            return sparql_literal(text, lang=typed["lang"])
        return sparql_literal(text)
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
TEXT_OPERATORS = frozenset(
    {SearchOperator.contains, SearchOperator.starts_with, SearchOperator.ends_with}
)
_STRING_FUNCTIONS = {
    SearchOperator.contains: "CONTAINS",
    SearchOperator.starts_with: "STRSTARTS",
    SearchOperator.ends_with: "STRENDS",
}


def search_operator(value) -> SearchOperator:
    """Return ``value`` as a :class:`SearchOperator` or raise."""
    try:
        return SearchOperator(value)
    except ValueError:
        allowed = ", ".join(op.value for op in SearchOperator)
        raise InvalidSparqlValue(
            f"Unknown operator {value!r}; allowed: {allowed}"
        ) from None


def sparql_filter(
    variable: str, operator, value: str, is_value_uri: bool = False
) -> str:
    """Return ``FILTER(...)`` comparing ``?variable`` with ``value``.

    Comparisons use the typed term from :func:`sparql_value`; the string
    operators compare the variable's string form with ``value`` as plain text
    (with ``is_value_uri``, ``value`` must still be a valid IRI).
    """
    operator = search_operator(operator)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable):
        raise InvalidSparqlValue(f"Not a variable name: {variable!r}")
    if operator in _COMPARISONS:
        term = sparql_value(value, is_uri=is_value_uri)
        return f"FILTER(?{variable} {_COMPARISONS[operator]} {term})"
    function = _STRING_FUNCTIONS[operator]
    if is_value_uri:
        sparql_iri(value)
    return f"FILTER({function}(STR(?{variable}), {sparql_literal(value)}))"
