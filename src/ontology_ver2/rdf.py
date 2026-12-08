from pathlib import Path

from rdflib import Graph


def load_graph(source: Graph | Path | str) -> Graph:
    if isinstance(source, Graph):
        return source
    path = Path(source)
    with path.open("rb") as stream:
        header = stream.read(512).lstrip(b"\xef\xbb\xbf \r\n\t")
    if header.startswith((b"<?xml", b"<rdf:RDF")) or path.suffix.lower() in {".xml", ".rdf"}:
        rdf_format = "xml"
    else:
        rdf_format = "turtle"
    return Graph().parse(path, format=rdf_format)
