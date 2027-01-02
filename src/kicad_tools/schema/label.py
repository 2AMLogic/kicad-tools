"""
Label models for net naming.

Labels assign names to nets and enable connections across the schematic.
"""

from __future__ import annotations

import uuid as uuid_mod
from dataclasses import dataclass

from kicad_tools.sexp import SExp
from kicad_tools.sexp.power import (
    LibSymbolLookup,
    is_local_power,
    is_power_flag,
    is_power_symbol,
    lib_symbol_key,
    names_net,
)


def label_net_name(text: str, sheet_path: str | None = None) -> str:
    """Spell a label as a PCB net. An empty sheet path identifies the root sheet."""
    leaf = text.replace("/", "{slash}")
    return leaf if sheet_path is None else f"{sheet_path}/{leaf}"


@dataclass
class Label:
    """
    A local net label.

    Labels assign a name to a wire/net at a specific point.
    The same label name on different wires connects them.
    """

    text: str
    position: tuple[float, float]
    rotation: float = 0
    uuid: str = ""

    def to_sexp(self) -> SExp:
        """Convert to S-expression.

        Format::

            (label "NAME" (at X Y ROT) (fields_autoplaced yes)
              (effects (font (size 1.27 1.27)) (justify left bottom))
              (uuid "..."))
        """
        label_uuid = self.uuid or str(uuid_mod.uuid4())
        effects = SExp.list(
            "effects",
            SExp.list("font", SExp.list("size", 1.27, 1.27)),
            SExp.list("justify", "left", "bottom"),
        )
        return SExp.list(
            "label",
            self.text,
            SExp.list("at", self.position[0], self.position[1], self.rotation),
            SExp.list("fields_autoplaced", "yes"),
            effects,
            SExp.list("uuid", label_uuid),
        )

    @classmethod
    def from_sexp(cls, sexp: SExp) -> Label:
        """Parse from S-expression."""
        text = sexp.get_string(0) or ""
        pos = (0.0, 0.0)
        rot = 0.0
        uuid = ""

        if at := sexp.find("at"):
            pos = (at.get_float(0) or 0, at.get_float(1) or 0)
            rot = at.get_float(2) or 0

        if uuid_node := sexp.find("uuid"):
            uuid = uuid_node.get_string(0) or ""

        return cls(text=text, position=pos, rotation=rot, uuid=uuid)

    def __repr__(self) -> str:
        return f"Label({self.text!r}, {self.position})"


@dataclass
class HierarchicalLabel:
    """
    A hierarchical label for connections between sheets.

    Hierarchical labels connect signals across schematic hierarchy.
    They appear on both the sub-sheet and the parent sheet.
    """

    text: str
    position: tuple[float, float]
    rotation: float = 0
    shape: str = "input"  # input, output, bidirectional, tri_state, passive
    uuid: str = ""

    def to_sexp(self) -> SExp:
        """Convert to S-expression.

        Format::

            (hierarchical_label "NAME" (shape SHAPE) (at X Y ROT)
              (fields_autoplaced yes)
              (effects (font (size 1.27 1.27)) (justify right))
              (uuid "..."))
        """
        label_uuid = self.uuid or str(uuid_mod.uuid4())
        justify = "right" if self.rotation == 180 else "left"
        effects = SExp.list(
            "effects",
            SExp.list("font", SExp.list("size", 1.27, 1.27)),
            SExp.list("justify", justify),
        )
        return SExp.list(
            "hierarchical_label",
            self.text,
            SExp.list("shape", self.shape),
            SExp.list("at", self.position[0], self.position[1], self.rotation),
            SExp.list("fields_autoplaced", "yes"),
            effects,
            SExp.list("uuid", label_uuid),
        )

    @classmethod
    def from_sexp(cls, sexp: SExp) -> HierarchicalLabel:
        """Parse from S-expression."""
        text = sexp.get_string(0) or ""
        pos = (0.0, 0.0)
        rot = 0.0
        shape = "input"
        uuid = ""

        if at := sexp.find("at"):
            pos = (at.get_float(0) or 0, at.get_float(1) or 0)
            rot = at.get_float(2) or 0

        if s := sexp.find("shape"):
            shape = s.get_string(0) or "input"

        if uuid_node := sexp.find("uuid"):
            uuid = uuid_node.get_string(0) or ""

        return cls(text=text, position=pos, rotation=rot, shape=shape, uuid=uuid)

    def __repr__(self) -> str:
        return f"HierarchicalLabel({self.text!r}, shape={self.shape})"


@dataclass
class GlobalLabel:
    """
    A global label for project-wide connections.

    Global labels connect signals across all sheets in a project
    without needing hierarchical connections.
    """

    text: str
    position: tuple[float, float]
    rotation: float = 0
    shape: str = "input"
    uuid: str = ""

    def to_sexp(self) -> SExp:
        """Convert to S-expression.

        Format::

            (global_label "NAME" (shape SHAPE) (at X Y ROT)
              (fields_autoplaced yes)
              (effects (font (size 1.27 1.27)) (justify left))
              (uuid "..."))
        """
        label_uuid = self.uuid or str(uuid_mod.uuid4())
        justify = "right" if self.rotation == 180 else "left"
        effects = SExp.list(
            "effects",
            SExp.list("font", SExp.list("size", 1.27, 1.27)),
            SExp.list("justify", justify),
        )
        return SExp.list(
            "global_label",
            self.text,
            SExp.list("shape", self.shape),
            SExp.list("at", self.position[0], self.position[1], self.rotation),
            SExp.list("fields_autoplaced", "yes"),
            effects,
            SExp.list("uuid", label_uuid),
        )

    @classmethod
    def from_sexp(cls, sexp: SExp) -> GlobalLabel:
        """Parse from S-expression."""
        text = sexp.get_string(0) or ""
        pos = (0.0, 0.0)
        rot = 0.0
        shape = "input"
        uuid = ""

        if at := sexp.find("at"):
            pos = (at.get_float(0) or 0, at.get_float(1) or 0)
            rot = at.get_float(2) or 0

        if s := sexp.find("shape"):
            shape = s.get_string(0) or "input"

        if uuid_node := sexp.find("uuid"):
            uuid = uuid_node.get_string(0) or ""

        return cls(text=text, position=pos, rotation=rot, shape=shape, uuid=uuid)

    def __repr__(self) -> str:
        return f"GlobalLabel({self.text!r})"


@dataclass
class PowerSymbol:
    """
    A power symbol (GND, +5V, +3.3V, etc.).

    Power symbols are special labels that connect to power nets.
    """

    lib_id: str
    position: tuple[float, float]
    rotation: float = 0
    uuid: str = ""
    value: str = ""  # The net name (GND, +5V, etc.)
    scope: str = "global"  # "local" for ``(power local)``: the name stays on its sheet
    # Whether the embedded pin type names a net; None when it is not known.
    names_net: bool | None = None

    @property
    def net_name(self) -> str | None:
        """The placed rail name, or None for a symbol that only declares a driver.

        The embedded pin type decides, whatever the symbol is called or its
        Value says. Without a definition only the name ``PWR_FLAG`` tells.
        """
        named = self.names_net
        if named is None:
            named = not is_power_flag(self.lib_id)
        if not named:
            return None
        return self.value or self.lib_id.split(":", 1)[-1]

    @classmethod
    def from_symbol_sexp(
        cls, sexp: SExp, lookup: LibSymbolLookup | None = None
    ) -> PowerSymbol | None:
        """
        Try to parse a power symbol from a symbol S-expression.

        Returns None if this is not a power symbol, as decided by the shared
        :func:`kicad_tools.sexp.power.is_power_symbol`. Pass *lookup* (for a
        loaded sheet, ``Schematic.lib_symbol_lookup``) so the embedded
        definition's ``(power)`` flag is honoured and power symbols from any
        library are recognised (#12108); without it only the stock library
        prefixes and a ``#`` reference identify one.
        """
        lib_id = ""
        if lid := sexp.find("lib_id"):
            lib_id = lid.get_string(0) or ""

        props: dict[str | None, str] = {}
        for prop in sexp.find_all("property"):
            props.setdefault(prop.get_string(0), prop.get_string(1) or "")
        value = props.get("Value", "")

        if not is_power_symbol(lib_id, props.get("Reference", ""), lookup=lookup, placed=sexp):
            return None

        pos = (0.0, 0.0)
        rot = 0.0
        uuid = ""

        if at := sexp.find("at"):
            pos = (at.get_float(0) or 0, at.get_float(1) or 0)
            rot = at.get_float(2) or 0

        if uuid_node := sexp.find("uuid"):
            uuid = uuid_node.get_string(0) or ""

        key = lib_symbol_key(sexp, lib_id)
        return cls(
            lib_id=lib_id,
            position=pos,
            rotation=rot,
            uuid=uuid,
            value=value,
            scope="local" if lookup is not None and is_local_power(lookup, key) else "global",
            names_net=None if lookup is None else names_net(lookup, key),
        )
