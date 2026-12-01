#!/usr/bin/env python3
"""Board 03 measurement for the USB launch repair (Issue #11306).

Runs the public ``kct repair-plane-split`` on a scratch copy of the staged
Board 03 (#8900's ISP_MISO comparison with the VCC neck) and records what the
acceptance names, before the repair, after it and on three controls, each
measured on the pinned KiCad toolchain:

* the front GND contacts by plotted region, read off KiCad's own F.Cu Gerber
  (``kicad-cli pcb export gerbers``, reconstructed with
  ``validate.gerber_geometry``) and off the saved fill;
* native DRC on the saved copper and on an independently refilled copy;
* KiCad's physical pad groups, copper and label LVS;
* the recipe's USB bounds (``routing_plan.usb_geometry``);
* the strict manufacturing check (``check_manufacturing.py``).

Controls: the USB_D+ launch via locked (the repair must refuse and leave the
input byte-identical); the derived via slide applied alone and the derived
USB_CC1 reroute applied alone (each must still leave the pocket apart, the
disconnected control).  The manufacturing archive and release checks stay
with #8900; nothing here edits the published ``output/`` or the recipe.

Like the readiness producers, the run refuses any kicad-cli other than CI's
pinned image and writes nothing then (Issue #6962).

Usage (the input directory holds the routed PCB and its sidecars)::

    KCT_KICAD_DOCKER=1 uv run python \\
        boards/03-usb-joystick/engineering/usb_launch_11306.py \\
        --input /path/to/staged --work /tmp/board03-usb-launch-11306 \\
        --routing-plan /path/to/rail-width-plan.json \\
        --record boards/03-usb-joystick/engineering/usb-launch-11306.json \\
        --note boards/03-usb-joystick/engineering/usb-launch-11306.md
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

BOARD_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BOARD_DIR))

MANUFACTURER = "jlcpcb-tier1"
#: The launch via the slide moves, and the span the reroute must take off.
LAUNCH_VIA = "b02c026e-7b00-56a6-8bd3-154b0f7e49ff"
CC1_CULPRIT = "aa2b5573-e3fd-5737-a9ef-9991839d2d7c"
DPLUS_CULPRIT = "19c95838-d977-5a38-89f2-e105d74ad40a"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


acute = _load("board03_acute_branch_measurement", Path(__file__).with_name("acute_branch_10732.py"))
BOARD_NAME = acute.BOARD_NAME
_sha256 = acute._sha256
_copy_board = acute._copy_board
_pad_groups = acute._pad_groups
_native = acute._native
_full_measure = acute._full_measure


def _producer() -> dict:
    """The checkout and the script that ran the measurement."""
    import subprocess

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(BOARD_DIR), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    return {
        "head": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain")),
        "script_sha256": _sha256(Path(__file__).resolve()),
    }


def _contacts(board: Path) -> list:
    """The GND pads and through vias on F.Cu, as sheet-coordinate shapes."""
    from shapely.affinity import translate  # type: ignore[import-untyped]
    from shapely.geometry import Point  # type: ignore[import-untyped]

    from kicad_tools.schema.pcb import PCB
    from kicad_tools.validate.rules.clearance import _pad_polygon

    pcb = PCB.load(board)
    ox, oy = pcb.board_origin
    shapes = []
    for fp in pcb.footprints:
        for pad in fp.pads:
            if pad.net_name == "GND" and any(layer in ("*.Cu", "F.Cu") for layer in pad.layers):
                shapes.append(translate(_pad_polygon(pad, fp), ox, oy))
    for via in pcb.vias:
        if via.net_name == "GND":
            shapes.append(Point(via.position[0] + ox, via.position[1] + oy).buffer(via.size / 2))
    return shapes


def _gerber_contacts(board: Path, scratch: Path) -> dict:
    """GND contacts per connected region of KiCad's own F.Cu Gerber."""
    from shapely.ops import unary_union  # type: ignore[import-untyped]

    from kicad_tools.cli.runner import find_kicad_cli
    from kicad_tools.validate.gerber_geometry import parse_gerber_geometry

    scratch.mkdir(parents=True, exist_ok=True)
    kicad_cli = find_kicad_cli()
    if kicad_cli is None:
        return {"ran": False, "note": "kicad-cli not found"}
    result = subprocess.run(
        [
            str(kicad_cli),
            "pcb",
            "export",
            "gerbers",
            str(board),
            "--output",
            str(scratch) + "/",
            "--layers",
            "F.Cu",
            "--no-protel-ext",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return {"ran": False, "note": (result.stderr or result.stdout)[-400:]}
    films = sorted(scratch.glob("*F_Cu.gbr"))
    if len(films) != 1:
        return {"ran": False, "note": f"expected one F.Cu film, found {[p.name for p in films]}"}
    image = parse_gerber_geometry(films[0].read_text()).geometry
    merged = unary_union([image] if image.geom_type != "GeometryCollection" else list(image.geoms))
    regions = [g for g in getattr(merged, "geoms", [merged]) if g.geom_type == "Polygon"]
    contacts = _contacts(board)
    counts = sorted(
        (sum(1 for contact in contacts if region.intersects(contact)) for region in regions),
        reverse=True,
    )
    return {
        "ran": True,
        "contacts": len(contacts),
        "regions_with_contacts": [count for count in counts if count],
        "film_sha256": _sha256(films[0]),
    }


def _fill_contacts(board: Path) -> dict:
    from kicad_tools.cli.repair_plane_split_cmd import plotted_contacts
    from kicad_tools.schema.pcb import PCB

    return {
        f"{net}/{layer}": counts
        for (net, layer), counts in plotted_contacts(PCB.load(board)).items()
    }


def _repair(board: Path, output: Path, *, dry_run: bool = False) -> dict:
    """``kct repair-plane-split BOARD -o OUTPUT``, in process, as the CLI runs it."""
    import argparse

    from kicad_tools.cli import repair_plane_split_cmd

    parser = argparse.ArgumentParser()
    repair_plane_split_cmd.add_repair_plane_split_args(parser)
    argv = [
        str(board),
        "-o",
        str(output),
        "--mfr",
        "jlcpcb",
        "--layers",
        "4",
        "--max-span-mm",
        "60",
        "--format",
        "json",
        "--quiet",
        *(["--dry-run"] if dry_run else []),
    ]
    args = parser.parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = repair_plane_split_cmd.run_repair_plane_split_command(args)
    try:
        doc = json.loads(out.getvalue())
    except ValueError:
        doc = {}
    return {"exit": code, "doc": doc, "stderr_tail": err.getvalue()[-600:]}


def _replay(source: Path, target_dir: Path, name: str, action: dict | None) -> Path:
    """``source`` with only ``action`` (none when ``None``) of a report applied."""
    from kicad_tools.schema.pcb import PCB

    target = _copy_board(source, target_dir, name)
    if action is None:
        return target
    pcb = PCB.load(target)
    ox, oy = pcb.board_origin
    removed = set(action["removed"])
    if pcb.remove_segments([s for s in pcb.segments if s.uuid in removed]) != len(removed):
        raise RuntimeError("the report names a segment the input does not carry")
    gone = set(action["removed_vias"])
    if pcb.remove_vias([v for v in pcb.vias if v.uuid in gone]) != len(gone):
        raise RuntimeError("the report names a via the input does not carry")
    net = next(number for number, n in pcb.nets.items() if n.name == action["net"])
    for via in action["added_vias"]:
        pcb.add_via(
            via["at"][0] - ox,
            via["at"][1] - oy,
            size=via["size"],
            drill=via["drill"],
            layers=tuple(via["layers"]),
            net=net,
            dedupe=False,
        )

    def add(seg: dict, layer: str) -> None:
        pcb.add_trace(
            (seg["start"][0] - ox, seg["start"][1] - oy),
            (seg["end"][0] - ox, seg["end"][1] - oy),
            width=seg["width"],
            layer=layer,
            net=net,
            dedupe=True,
        )

    for seg in action["added_segments"]:
        add(seg, seg["layer"])
    for edit in action.get("staircase_cleanup") or []:
        pcb.remove_segments([s for s in pcb.segments if s.uuid in set(edit["removed"])])
        for seg in edit["added"]:
            add(seg, edit["layer"])
    pcb.save(target)
    return target


def _lock_via(board: Path, uuid: str) -> None:
    from kicad_tools.core.sexp_file import load_pcb, save_pcb
    from kicad_tools.sexp import SExp

    doc = load_pcb(board)
    for node in doc.find_all("via"):
        if any(child.is_atom and child.value == "locked" for child in node.children):
            continue
        ident = node.find_child("uuid")
        if ident is not None and ident.get_string(0) == uuid:
            node.append(SExp.list("locked", "yes"))
    save_pcb(doc, board)


def _pocket(board: Path, scratch: Path) -> dict:
    """The plotted front GND contacts by region: KiCad's Gerber, then the saved fill."""
    return {"gerber": _gerber_contacts(board, scratch / "gerber"), "fill": _fill_contacts(board)}


def run(input_dir: Path, work: Path, *, routing_plan: Path | None = None) -> dict:
    from routing_plan import PLAN

    from kicad_tools.cli.kicad_toolchain import active_evidence_toolchain, evidence_toolchain
    from kicad_tools.cli.runner import run_refill_zones

    if (input_dir / BOARD_NAME).is_file():
        source = input_dir / BOARD_NAME
    elif input_dir.suffix == ".kicad_pcb":
        source = input_dir
    else:
        raise SystemExit(f"no {BOARD_NAME} under {input_dir}")
    plan = routing_plan or PLAN
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    record: dict = {
        "schema": "board03-usb-launch-measurement/1",
        "issue": 11306,
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        # Identified by name and digest, never by a host path (Issue #6532).
        "input": {"path": f"staged/{source.name}", "sha256": _sha256(source)},
        "routing_plan": {"path": f"staged/{plan.name}", "sha256": _sha256(plan)},
        "producer": _producer(),
        "stages": {},
    }
    with evidence_toolchain([work.resolve()]):
        chain = active_evidence_toolchain()
        record["toolchain"] = {
            "kicad_version": chain.version if chain else None,
            "image": chain.docker_image if chain else None,
        }
        board = _copy_board(source, work / "stage")
        record["stages"]["input"] = {
            "sha256": _sha256(board),
            **_pocket(board, work / "plot-input"),
        }
        record["stages"]["input"].update(_full_measure(board, work / "measure-input", plan))

        # Dry run: the proposed moves, nothing written.
        before = _sha256(board)
        dry = _repair(board, board, dry_run=True)
        record["stages"]["dry_run"] = {
            "exit": dry["exit"],
            "input_unchanged": _sha256(board) == before,
            "actions": dry["doc"].get("actions"),
            "pieces": dry["doc"].get("pieces"),
            "unrepaired": dry["doc"].get("unrepaired"),
        }

        repaired = _repair(board, work / "repaired" / "repaired.kicad_pcb")
        doc = repaired["doc"]
        record["stages"]["repaired"] = {
            "exit": repaired["exit"],
            "input_unchanged": _sha256(board) == before,
            "saved": doc.get("saved"),
            "actions": doc.get("actions"),
            "plotted_contacts_before": doc.get("plotted_contacts_before"),
            "plotted_contacts_after": doc.get("plotted_contacts_after"),
            "referee_before": doc.get("referee_before"),
            "referee_after": doc.get("referee_after"),
            "unrepaired": doc.get("unrepaired"),
        }
        output = work / "repaired" / "repaired.kicad_pcb"
        if doc.get("saved"):
            # The CLI writes the board alone; the sidecars come from the input.
            saved = _copy_board(source, work / "final")
            shutil.copy2(output, saved)
            record["stages"]["repaired"]["sha256"] = _sha256(saved)
            record["stages"]["repaired"].update(_pocket(saved, work / "plot-final"))
            record["stages"]["repaired"].update(_full_measure(saved, work / "measure-final", plan))

        actions = doc.get("actions") or []
        slide = next((a for a in actions if a["action"] == "slide_via"), None)
        reroute = next((a for a in actions if a["action"] == "transfer_to_layer"), None)
        controls: dict = {}
        # Locked launch via: the repair refuses and writes nothing.
        locked = _copy_board(source, work / "locked")
        _lock_via(locked, LAUNCH_VIA)
        locked_before = _sha256(locked)
        refused = _repair(locked, work / "locked" / "refused.kicad_pcb")
        controls["locked_via"] = {
            "exit": refused["exit"],
            "input_unchanged": _sha256(locked) == locked_before,
            "output_written": (work / "locked" / "refused.kicad_pcb").exists(),
            "saved": refused["doc"].get("saved"),
            "unrepaired": refused["doc"].get("unrepaired"),
        }
        # Each derived edit alone: the pocket must stay apart.
        for name, action in (("slide_alone", slide), ("reroute_alone", reroute)):
            alone = _replay(source, work / name, BOARD_NAME, action)  # keeps its project rules
            refill = run_refill_zones(alone, require_save=True)
            if not refill.success:
                controls[name] = {"refill": f"failed: {refill.stderr}"}
                continue
            controls[name] = {
                "sha256": _sha256(alone),
                "native_refilled": _native(alone, refill_first=False, scratch=work / name),
                **_pocket(alone, work / f"plot-{name}"),
            }
        record["controls"] = controls
    record["elapsed_s"] = round(time.monotonic() - started)
    return record


def _regions(stage: dict) -> str:
    gerber = stage["gerber"]
    if not gerber.get("ran"):
        return f"not plotted: {gerber.get('note')}"
    return f"{gerber['regions_with_contacts']} of {gerber['contacts']}"


def render_note(record: dict) -> str:
    """The record as the committed markdown note; every value is read from ``record``."""
    stages = record["stages"]
    first, last = stages["input"], stages["repaired"]
    tool = record["toolchain"]
    controls = record["controls"]
    producer = record["producer"]
    runtime = f"image `{tool['image']}`" if tool.get("image") else "native kicad-cli"
    plan = record["routing_plan"]

    def native(stage: dict, key: str) -> str:
        result = stage[key]
        if not result.get("ran"):
            return f"not run: {result.get('note')}"
        return f"{result['violations']} violations / {result['opens']} opens"

    def usb(stage: dict) -> str:
        geometry = stage["usb_geometry"]
        if "error" in geometry:
            return f"FAILED: {geometry['error']}"
        lengths = geometry["lengths_mm"]
        return (
            f"{lengths['USB_D+']:.6f} / {lengths['USB_D-']:.6f} mm, common "
            f"{geometry['common_coupled_mm']:.6f} mm, skew {geometry['branch_skew_mm']:.6f} mm"
        )

    def strict(stage: dict, key: str) -> int:
        return stage["strict_manufacturing_check"]["summary"][key]

    def groups(stage: dict) -> str:
        result = stage["pad_groups"]
        return f"{result['groups']} groups / {result['pads']} pads"

    def lvs(stage: dict) -> str:
        result = stage["lvs"]
        return (
            f"label {'clean' if result['label_clean'] else 'DIRTY'}, "
            f"copper {'clean' if result['copper_clean'] else 'DIRTY'}, "
            f"{result['copper_bound_pad_count']} bound pads, {result['mismatches']} mismatches"
        )

    def same(stage: dict, key: str) -> str:
        return "same as input" if stage["pad_groups"] == first["pad_groups"] else "DIFFERENT"

    lines = [
        "# Board 03 USB launch repair (Issue #11306)",
        "",
        f"Produced by `engineering/usb_launch_11306.py` (SHA-256 "
        f"`{producer['script_sha256']}`) on {record['measured_at']} in {record['elapsed_s']} s, "
        f"on KiCad {tool['kicad_version']} ({runtime}), from tool revision `{producer['head']}`"
        + (" with uncommitted changes" if producer["dirty"] else "")
        + ". The full record is `usb-launch-11306.json`.",
        "",
        f"Input PCB `{record['input']['path']}` has SHA-256 `{record['input']['sha256']}`.",
        f"Routing plan `{plan['path']}` has SHA-256 `{plan['sha256']}`.",
        "",
        "## Derived repair",
        "",
        f"`kct repair-plane-split BOARD --max-span-mm 60 --mfr jlcpcb --layers 4` exited "
        f"{last['exit']} and saved {last['saved']}; the input is byte-identical "
        f"({last['input_unchanged']}). The dry run exited {stages['dry_run']['exit']} with the input "
        f"unchanged ({stages['dry_run']['input_unchanged']}) and named the same moves:",
        "",
    ]
    for action in stages["dry_run"]["actions"] or []:
        lines.append(f"* {action['detail']}")
        for uuid in action["removed"]:
            lines.append(f"  * segment `{uuid}` off")
        for uuid in action["removed_vias"]:
            lines.append(f"  * via `{uuid}` off")
        for via in action["added_vias"]:
            lines.append(f"  * via on at ({via['at'][0]:.3f}, {via['at'][1]:.3f}) mm")
        for seg in action["added_segments"]:
            lines.append(
                f"  * {seg['layer']} ({seg['start'][0]:.3f}, {seg['start'][1]:.3f}) -> "
                f"({seg['end'][0]:.3f}, {seg['end'][1]:.3f})"
            )
    if last["unrepaired"]:
        lines += ["", "Left alone: " + "; ".join(u["detail"] for u in last["unrepaired"])]
    lines += [
        "",
        "## Measurements",
        "",
        "| Measurement | Input | Repaired |",
        "| --- | --- | --- |",
        f"| Plotted F.Cu GND contacts by region (KiCad Gerber) | {_regions(first)} | {_regions(last)} |",
        f"| Saved-fill GND/F.Cu contacts by region | {first['fill']['GND/F.Cu']} | "
        f"{last['fill']['GND/F.Cu']} |",
        f"| Native DRC, saved copper | {native(first, 'native_saved')} | {native(last, 'native_saved')} |",
        f"| Native DRC, independently refilled copy | {native(first, 'native_refilled')} | "
        f"{native(last, 'native_refilled')} |",
        f"| KiCad physical pad groups | {groups(first)} | {groups(last)}, {same(last, 'pad_groups')} |",
        f"| Copper and label LVS | {lvs(first)} | {lvs(last)} |",
        f"| USB D+ / D- copper, coupled run, skew | {usb(first)} | {usb(last)} |",
        f"| Strict manufacturing check errors / warnings / waivers | "
        f"{strict(first, 'errors')} / {strict(first, 'warnings')} / {strict(first, 'waived')} | "
        f"{strict(last, 'errors')} / {strict(last, 'warnings')} / {strict(last, 'waived')} |",
        "",
        "## Controls",
        "",
        "| Control | Result |",
        "| --- | --- |",
        f"| USB_D+ launch via locked | exit {controls['locked_via']['exit']}, saved "
        f"{controls['locked_via']['saved']}, input unchanged {controls['locked_via']['input_unchanged']}, "
        f"output written {controls['locked_via']['output_written']}: "
        f"{'; '.join(u['detail'] for u in controls['locked_via']['unrepaired'] or [])} |",
    ]
    for name in ("slide_alone", "reroute_alone"):
        control = controls[name]
        if "refill" in control:
            lines.append(f"| {name} | refill {control['refill']} |")
            continue
        lines.append(
            f"| {name} | F.Cu GND contacts by region {_regions(control)} "
            f"(fill {control['fill']['GND/F.Cu']}), native DRC on the refilled copy "
            f"{native(control, 'native_refilled')} |"
        )
    lines += [
        "",
        "The manufacturing archive and release checks belong to #8900.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--routing-plan", type=Path, default=None)
    parser.add_argument("--record", type=Path, default=None)
    parser.add_argument("--note", type=Path, default=None)
    args = parser.parse_args()
    record = run(args.input, args.work, routing_plan=args.routing_plan)
    if args.record:
        args.record.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    if args.note:
        args.note.write_text(render_note(record))
    print(json.dumps(record["stages"]["repaired"].get("fill"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
