import { describe, expect, it } from "vitest";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { loadBoardDossier, parseCsv, parsePcbGeometry } from "./loadBoardDossier.ts";
import { fleetRefereeForSlug, loadFleetReferee } from "./fleetReferee.ts";

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
const REPO_BOARDS = resolve(MODULE_DIR, "..", "..", "..", "boards");
const EMPTY_STAGED = resolve(MODULE_DIR, "__nonexistent_staged__");

describe("parseCsv", () => {
  it("handles quoted comma-separated designator lists", () => {
    const rows = parseCsv(
      'Comment,Designator,Footprint,LCSC Part #\n100nF,"C1,C2,C3",Capacitor_SMD:C_0603,C14663\n',
    );
    expect(rows).toEqual([
      ["Comment", "Designator", "Footprint", "LCSC Part #"],
      ["100nF", "C1,C2,C3", "Capacitor_SMD:C_0603", "C14663"],
    ]);
  });
});

describe("parsePcbGeometry", () => {
  it("extracts copper layers, stackup thickness and routed segment lengths", () => {
    const sample = `(kicad_pcb
\t(general
\t\t(thickness 1.6)
\t)
\t(title_block
\t\t(title "Demo JLC04161H-7628")
\t)
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(2 "B.Cu" signal)
\t)
\t(setup
\t\t(stackup
\t\t\t(layer "F.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(layer "dielectric 1"
\t\t\t\t(type "core")
\t\t\t\t(thickness 1.53)
\t\t\t\t(material "FR4")
\t\t\t\t(epsilon_r 4.6)
\t\t\t)
\t\t\t(layer "B.Cu"
\t\t\t\t(type "copper")
\t\t\t\t(thickness 0.035)
\t\t\t)
\t\t\t(copper_finish "ENIG")
\t\t)
\t)
\t(net 1 "CLK")
\t(segment (start 0 0) (end 3 4) (width 0.18) (layer "F.Cu") (net 1))
)`;
    const geo = parsePcbGeometry(sample);
    expect(geo.copperLayerNames).toEqual(["F.Cu", "B.Cu"]);
    expect(geo.copperFinish).toBe("ENIG");
    expect(geo.stackupLayers).toHaveLength(3);
    expect(geo.netLengthsMm.get("CLK")).toBeCloseTo(5.0, 5);
  });
});

describe("loadBoardDossier against committed demo boards", () => {
  it("loads Board 07 6-layer JLC06161H-2116A stackup, SDRAM match-groups and 43 JLCPCB placements", () => {
    const dossier = loadBoardDossier(
      "07-matchgroup-test",
      join(REPO_BOARDS, "07-matchgroup-test"),
      EMPTY_STAGED,
    );
    expect(dossier.stackupTiming.stackupCode).toBe("JLC06161H-2116A");
    expect(dossier.stackupTiming.copperLayers).toBe(6);
    expect(dossier.stackupTiming.targetImpedanceOhm).toBe(50);
    expect(dossier.stackupTiming.matchGroups.map((g) => g.name)).toEqual([
      "SDRAM_BYTE0",
      "SDRAM_BYTE1",
      "SDRAM_ADDRESS",
      "SDRAM_COMMAND",
    ]);
    expect(dossier.stackupTiming.matchGroups.every((g) => g.withinBudget)).toBe(true);
    expect(dossier.bomCpl.totalPlacements).toBe(43);
    expect(dossier.bomCpl.smtCount).toBe(40);
    expect(dossier.bomCpl.thtCount).toBe(3);
    expect(dossier.signoff.lvs?.clean).toBe(true);
    expect(dossier.signoff.lvs?.copperBoundPadCount).toBe(216);
  });

  it("loads Board 06 coupled LVDS differential pairs and catches TraceMaker via_in_pad in referee", () => {
    const dossier = loadBoardDossier(
      "06-diffpair-test",
      join(REPO_BOARDS, "06-diffpair-test"),
      EMPTY_STAGED,
    );
    expect(dossier.stackupTiming.stackupCode).toBe("JLC04161H-7628");
    expect(dossier.stackupTiming.diffPairs).toHaveLength(4);
    expect(dossier.signoff.referee?.kct?.cleanPass).toBe(true);
    expect(dossier.signoff.referee?.tracemaker?.drcErrors).toBe(0);
    expect(dossier.signoff.referee?.tracemaker?.viaInPadErrors).toBe(10);
    expect(dossier.signoff.referee?.tracemaker?.cleanPass).toBe(false);
  });
});

describe("loadFleetReferee", () => {
  it("loads frozen fleet referee rows excluding unbuilt stub board 08", () => {
    const data = loadFleetReferee();
    expect(data).not.toBeNull();
    expect(data?.boards.map((b) => b.boardId)).not.toContain("08");
    expect(fleetRefereeForSlug("06-diffpair-test")?.tracemaker?.viaInPadErrors).toBe(10);
  });
});
