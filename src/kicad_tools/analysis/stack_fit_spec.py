"""Version 1 geometry and placement declarations for one inter-board cavity."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, model_validator

XY = tuple[float, float]
XYZ = tuple[float, float, float]


class SpecModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Transform(SpecModel):
    origin_mm: XY = (0, 0)
    flip_axis: Literal["none", "x", "y"] = "none"
    rotate_deg: float = 0
    translate_mm: XY = (0, 0)


class Envelope(SpecModel):
    mode: Literal["replace", "supplement"] = "replace"
    references: list[str] = Field(default_factory=list)
    lib_id: str | None = None
    center_mm: XY | Literal["pad_center"] = (0, 0)
    shape: Literal["circle", "rect", "polygon"]
    radius_mm: PositiveFloat | None = None
    size_mm: tuple[PositiveFloat, PositiveFloat] | None = None
    points_mm: list[XY] | None = Field(default=None, min_length=3)
    projection_mm: NonNegativeFloat | None = None
    body_height_mm: NonNegativeFloat | None = None
    tail_depth_mm: NonNegativeFloat | None = None

    @model_validator(mode="after")
    def check_dimensions(self) -> Envelope:
        if not (self.references or self.lib_id):
            raise ValueError("envelope needs references or lib_id")
        dimensions = {"circle": self.radius_mm, "rect": self.size_mm, "polygon": self.points_mm}
        if dimensions[self.shape] is None or sum(v is not None for v in dimensions.values()) != 1:
            raise ValueError("circle needs radius_mm, rect needs size_mm, polygon needs points_mm")
        if self.projection_mm is not None and (
            self.body_height_mm is not None or self.tail_depth_mm is not None
        ):
            raise ValueError("use projection_mm or seating-plane heights")
        if (
            self.projection_mm is None
            and self.body_height_mm is None
            and self.tail_depth_mm is None
        ):
            raise ValueError("envelope needs projection_mm, body_height_mm or tail_depth_mm")
        return self


class Wire(SpecModel):
    name: str | None = None
    samples: list[XYZ] | None = Field(default=None, min_length=2)
    csv: str | None = None
    frame: Literal["board_3d", "sheet_xy_z"] = "sheet_xy_z"
    radius_mm: PositiveFloat | None = None
    diameter_mm: PositiveFloat | None = None
    gauge_awg: int | None = Field(default=None, ge=-3, le=40)
    allowance_mm: NonNegativeFloat = 0
    net: str | None = None
    projection_mm: NonNegativeFloat | None = None

    @model_validator(mode="after")
    def check_source(self) -> Wire:
        if sum(v is not None for v in (self.csv, self.samples, self.net)) != 1:
            raise ValueError("wire needs one of csv, samples or fitted net")
        sizes = sum(v is not None for v in (self.radius_mm, self.diameter_mm, self.gauge_awg))
        if sizes > 1 or (self.net is None and sizes != 1):
            raise ValueError("specify one wire radius_mm, diameter_mm or gauge_awg")
        if self.net is None and self.projection_mm is not None:
            raise ValueError("projection_mm is for fitted centrelines")
        return self


class BoardSpec(SpecModel):
    pcb: str = Field(min_length=1)
    label: str | None = None
    facing_surface: Literal["F.Cu", "B.Cu"]
    board_thickness_mm: PositiveFloat | None = None
    transform: Transform = Field(default_factory=Transform)
    envelopes: list[Envelope] = Field(default_factory=list)
    wires: list[Wire] = Field(default_factory=list)
    fitted_centerline_export: str | None = None


class StackSpec(SpecModel):
    version: int = Field(ge=1, le=1)
    face_to_face_mm: PositiveFloat
    board_a: BoardSpec
    board_b: BoardSpec

    @model_validator(mode="after")
    def check_faces(self) -> StackSpec:
        for board, unflipped_face in ((self.board_a, "F.Cu"), (self.board_b, "B.Cu")):
            if (board.transform.flip_axis == "none") != (board.facing_surface == unflipped_face):
                raise ValueError(
                    f"flip_axis is inconsistent with facing surface {board.facing_surface}"
                )
        return self
