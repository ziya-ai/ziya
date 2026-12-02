"""
Unified AST representation for Ziya.

This module provides a language-agnostic representation of Abstract Syntax Trees,
allowing consistent handling of code structures across different programming languages.
"""

import json
from typing import Dict, List, Optional, Any, Tuple, Set
import itertools
import sys
import logging

logger = logging.getLogger(__name__)

# Node ids are integers from one process-wide counter: unique across every
# AST in the process (the project AST is a merge of the per-file ones), and
# a few bytes each.  They were uuid4 strings, 36 characters stored four
# times per node and edge, which was 42% of the disk cache.  Ids are not
# stable across processes; the disk form uses per-file row numbers.
_new_id = itertools.count(1).__next__

_SCALAR_TYPES = frozenset((str, int, float, bool, type(None)))


def _attr_key(attrs: Dict[str, Any]) -> Optional[tuple]:
    """Key under which equal attribute dicts are stored once, or None when
    a value is a container (those are stored per node).  The value's type
    is part of the key because ``1 == True == 1.0``."""
    key = []
    for k, v in attrs.items():
        c = v.__class__
        if c not in _SCALAR_TYPES:
            return None
        key.append((k, c, v))
    return tuple(key)


class _SharedAttrs(dict):
    """Attributes of a node or edge loaded from the disk cache.

    One instance serves every node of the file that has the same
    attributes (603k nodes had 33k distinct values), so it is read-only:
    a write through one node would show on all the others.  To change a
    node's attributes, assign it a new dict (``node.attributes = {...}``).
    Reads, ``repr`` and ``json.dumps`` are those of a plain dict.
    """

    __slots__ = ()

    def _read_only(self, *args, **kwargs):
        raise TypeError(
            "attributes loaded from the AST cache are shared between nodes and "
            "read-only; assign a new dict to .attributes instead")

    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only

class SourceLocation:
    """Represents a location in source code."""

    __slots__ = ('file_path', 'start_line', 'start_column', 'end_line', 'end_column')

    def __init__(self, file_path: str, start_line: int, start_column: int, 
                 end_line: int, end_column: int):
        """
        Initialize a source location.
        
        Args:
            file_path: Path to the source file
            start_line: Starting line number (1-based)
            start_column: Starting column number (1-based)
            end_line: Ending line number (1-based)
            end_column: Ending column number (1-based)
        """
        self.file_path = file_path
        self.start_line = start_line
        self.start_column = start_column
        self.end_line = end_line
        self.end_column = end_column
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            'file_path': self.file_path,
            'start_line': self.start_line,
            'start_column': self.start_column,
            'end_line': self.end_line,
            'end_column': self.end_column
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'SourceLocation':
        """Create from dictionary representation."""
        return cls(
            file_path=data['file_path'],
            start_line=data['start_line'],
            start_column=data['start_column'],
            end_line=data['end_line'],
            end_column=data['end_column']
        )


class Node:
    """Represents a node in the unified AST."""

    __slots__ = ('node_id', 'node_type', 'name', 'source_location', '_attributes')

    @property
    def attributes(self) -> Dict[str, Any]:
        # Created on first access, so a node without attributes holds no dict.
        if self._attributes is None:
            self._attributes = {}
        return self._attributes

    @attributes.setter
    def attributes(self, value: Optional[Dict[str, Any]]) -> None:
        self._attributes = value or None

    def __init__(self, node_id: str, node_type: str, name: str, 
                 source_location: SourceLocation, attributes: Optional[Dict[str, Any]] = None):
        """
        Initialize an AST node.
        
        Args:
            node_id: Unique identifier for the node
            node_type: Type of the node (e.g., 'function', 'class', 'variable')
            name: Name of the node
            source_location: Location in source code
            attributes: Additional attributes for the node
        """
        self.node_id = node_id
        self.node_type = node_type
        self.name = name
        self.source_location = source_location
        self._attributes = attributes or None
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            'node_id': self.node_id,
            'node_type': self.node_type,
            'name': self.name,
            'source_location': self.source_location.to_dict(),
            'attributes': self._attributes or {}
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Node':
        """Create from dictionary representation."""
        return cls(
            node_id=data['node_id'],
            node_type=data['node_type'],
            name=data['name'],
            source_location=SourceLocation.from_dict(data['source_location']),
            attributes=data['attributes']
        )


class Edge:
    """Represents an edge between nodes in the unified AST."""

    __slots__ = ('source_id', 'target_id', 'edge_type', '_attributes')

    @property
    def attributes(self) -> Dict[str, Any]:
        # Created on first access: most edges have none, and an empty dict
        # per edge was 64 bytes times every edge in the index.
        if self._attributes is None:
            self._attributes = {}
        return self._attributes

    @attributes.setter
    def attributes(self, value: Optional[Dict[str, Any]]) -> None:
        self._attributes = value or None

    def __init__(self, source_id: str, target_id: str, edge_type: str, 
                 attributes: Optional[Dict[str, Any]] = None):
        """
        Initialize an AST edge.
        
        Args:
            source_id: ID of the source node
            target_id: ID of the target node
            edge_type: Type of the edge (e.g., 'contains', 'calls', 'imports')
            attributes: Additional attributes for the edge
        """
        self.source_id = source_id
        self.target_id = target_id
        self.edge_type = edge_type
        self._attributes = attributes or None
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary representation."""
        return {
            'source_id': self.source_id,
            'target_id': self.target_id,
            'edge_type': self.edge_type,
            'attributes': self._attributes or {}
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Edge':
        """Create from dictionary representation."""
        return cls(
            source_id=data['source_id'],
            target_id=data['target_id'],
            edge_type=data['edge_type'],
            attributes=data['attributes']
        )


class UnifiedAST:
    """Language-agnostic unified AST representation."""
    
    def __init__(self):
        """Initialize an empty unified AST."""
        self.nodes: Dict[str, Node] = {}
        self.edges: List[Edge] = []
        self.metadata: Dict[str, Any] = {
            'language': None,
            'file_path': None,
            'version': '1.0'
        }
    
    def add_node(self, node_type: str, name: str, source_location: SourceLocation, 
                 attributes: Optional[Dict[str, Any]] = None) -> str:
        """
        Add a node to the AST.
        
        Args:
            node_type: Type of the node
            name: Name of the node
            source_location: Location in source code
            attributes: Additional attributes
            
        Returns:
            ID of the created node
        """
        node_id = _new_id()
        node = Node(node_id, node_type, name, source_location, attributes)
        self.nodes[node_id] = node
        return node_id
    
    def add_edge(self, source_id: str, target_id: str, edge_type: str, 
                 attributes: Optional[Dict[str, Any]] = None) -> None:
        """
        Add an edge between nodes.
        
        Args:
            source_id: ID of the source node
            target_id: ID of the target node
            edge_type: Type of the edge
            attributes: Additional attributes
        """
        edge = Edge(source_id, target_id, edge_type, attributes)
        self.edges.append(edge)
    
    def set_metadata(self, key: str, value: Any) -> None:
        """
        Set metadata for the AST.
        
        Args:
            key: Metadata key
            value: Metadata value
        """
        self.metadata[key] = value
    
    def to_dict(self) -> dict:
        """Serialize to a plain dict (for embedding in cache files)."""
        return {
            'metadata': self.metadata,
            'nodes': {nid: n.to_dict() for nid, n in self.nodes.items()},
            'edges': [e.to_dict() for e in self.edges],
        }

    @classmethod
    def from_dict(cls, data: dict) -> 'UnifiedAST':
        """Reconstruct from a plain dict (inverse of to_dict)."""
        ast = cls()
        ast.metadata = data.get('metadata', {})
        # Keyed by the node's own id, not the mapping key: JSON turns an
        # integer key into a string, and edges refer to the id.
        for nd in data.get('nodes', {}).values():
            node = Node.from_dict(nd)
            ast.nodes[node.node_id] = node
        for ed in data.get('edges', []):
            ast.edges.append(Edge.from_dict(ed))
        return ast

    def to_compact(self) -> dict:
        """Serialize for the disk cache.

        ``{"m": metadata, "t": [type names], "a": [attribute dicts],
        "n": [node rows], "e": [edge rows]}``.
        A node row is ``[type, name, start_line, start_column, end_line,
        end_column]``, then an index into ``a`` when it has attributes (-1
        when it has none but a path follows), then its file path when that
        differs from ``metadata['file_path']``.  An edge row is ``[source
        row, target row, type]`` plus an index into ``a`` when it has
        attributes.  ``type`` indexes ``t``; node references are row
        numbers, so the form carries no ids.  Attribute dicts whose values
        are all scalars are stored once per file however many nodes have
        them.  Same content as ``to_dict`` at about a sixth of the size.
        """
        path = self.metadata.get('file_path')
        types: List[str] = []
        type_ix: Dict[str, int] = {}

        def tix(name: str) -> int:
            i = type_ix.get(name)
            if i is None:
                i = type_ix[name] = len(types)
                types.append(name)
            return i

        table: List[dict] = []
        by_id: Dict[int, int] = {}
        by_value: Dict[tuple, int] = {}

        def aix(attrs: dict) -> int:
            # by_id first: an index loaded from the cache already shares its
            # dicts, and those need no key built.
            i = by_id.get(id(attrs))
            if i is None:
                key = _attr_key(attrs)
                i = by_value.get(key) if key is not None else None
                if i is None:
                    i = len(table)
                    table.append(attrs)
                    if key is not None:
                        by_value[key] = i
                by_id[id(attrs)] = i
            return i

        rows: List[list] = []
        row_of: Dict[Any, int] = {}
        for nid, n in self.nodes.items():
            row_of[nid] = len(rows)
            loc = n.source_location
            row = [tix(n.node_type), n.name, loc.start_line, loc.start_column,
                   loc.end_line, loc.end_column]
            if loc.file_path != path:
                row.append(aix(n._attributes) if n._attributes else -1)
                row.append(loc.file_path)
            elif n._attributes:
                row.append(aix(n._attributes))
            rows.append(row)
        edges: List[list] = []
        for e in self.edges:
            src, dst = row_of.get(e.source_id), row_of.get(e.target_id)
            if src is None or dst is None:
                continue  # endpoint not in this AST; merge() drops these too
            row = [src, dst, tix(e.edge_type)]
            if e._attributes:
                row.append(aix(e._attributes))
            edges.append(row)
        return {'m': self.metadata, 't': types, 'a': table, 'n': rows, 'e': edges}

    @classmethod
    def from_compact(cls, data: dict) -> 'UnifiedAST':
        """Rebuild from ``to_compact`` output, with fresh process-unique ids.

        The file path is one string shared by every node of the file, and
        type and name strings are interned, so repeated values cost one
        object.  Attribute dicts come back as shared, read-only
        ``_SharedAttrs``.  Raises on input that is not in the compact form.
        """
        ast = cls()
        ast.metadata = data.get('m') or {}
        path = ast.metadata.get('file_path')
        intern = sys.intern
        types = [intern(t) for t in data['t']]
        table = [_SharedAttrs(a) for a in data['a']]
        ids: List[int] = []
        nodes = ast.nodes
        for row in data['n']:
            nid = _new_id()
            ids.append(nid)
            name = row[1]
            if type(name) is str:
                name = intern(name)
            extra = len(row)
            nodes[nid] = Node(
                nid, types[row[0]], name,
                SourceLocation(row[7] if extra > 7 else path,
                               row[2], row[3], row[4], row[5]),
                table[row[6]] if extra > 6 and row[6] >= 0 else None)
        append = ast.edges.append
        for row in data['e']:
            append(Edge(ids[row[0]], ids[row[1]], types[row[2]],
                        table[row[3]] if len(row) > 3 else None))
        return ast

    def to_json(self) -> str:
        """
        Serialize to JSON format.
        
        Returns:
            JSON string representation
        """
        data = {
            'metadata': self.metadata,
            'nodes': {node_id: node.to_dict() for node_id, node in self.nodes.items()},
            'edges': [edge.to_dict() for edge in self.edges]
        }
        return json.dumps(data, indent=2)
    
    @classmethod
    def from_json(cls, json_data: str) -> 'UnifiedAST':
        """
        Deserialize from JSON format.
        
        Args:
            json_data: JSON string representation
            
        Returns:
            UnifiedAST instance
        """
        return cls.from_dict(json.loads(json_data))
    
    def merge(self, other: 'UnifiedAST') -> None:
        """
        Merge another AST into this one.
        
        Args:
            other: Another UnifiedAST to merge
        """
        logger.debug(f"Merging AST: current has {len(self.nodes)} nodes, other has {len(other.nodes)} nodes")
        
        # Add nodes from other AST
        for node_id, node in other.nodes.items():
            if node_id not in self.nodes:
                self.nodes[node_id] = node
        
        logger.debug(f"After node merge: {len(self.nodes)} total nodes")
        
        # Add edges from other AST
        for edge in other.edges:
            # Check if both source and target nodes exist in this AST
            if edge.source_id in self.nodes and edge.target_id in self.nodes:
                self.edges.append(edge)
    
    def get_node_by_location(self, file_path: str, line: int, column: int) -> Optional[Node]:
        """
        Find a node at the given source location.
        
        Args:
            file_path: Path to the file
            line: Line number (1-based)
            column: Column number (1-based)
            
        Returns:
            Node at the location or None if not found
        """
        candidates = []
        
        for node in self.nodes.values():
            loc = node.source_location
            if (loc.file_path == file_path and
                loc.start_line <= line <= loc.end_line and
                (loc.start_line != line or loc.start_column <= column) and
                (loc.end_line != line or column <= loc.end_column)):
                candidates.append(node)
        
        if not candidates:
            return None
        
        # Return the most specific (smallest) node
        return min(candidates, key=lambda n: (
            (n.source_location.end_line - n.source_location.start_line),
            (n.source_location.end_column - n.source_location.start_column)
        ))
    
    def get_nodes_by_type(self, node_type: str) -> List[Node]:
        """
        Get all nodes of a specific type.
        
        Args:
            node_type: Type of nodes to find
            
        Returns:
            List of matching nodes
        """
        return [node for node in self.nodes.values() if node.node_type == node_type]
    
    def get_nodes_by_name(self, name: str) -> List[Node]:
        """
        Get all nodes with a specific name.
        
        Args:
            name: Name to search for
            
        Returns:
            List of matching nodes
        """
        return [node for node in self.nodes.values() if node.name == name]
