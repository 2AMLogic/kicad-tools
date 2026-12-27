import { describe, expect, it } from "vitest";
import { readdirSync } from "node:fs";
import {
  extras,
  harnesses,
  parseExtras,
  parseHarnesses,
  parsePythonMinimum,
  parseSkill,
  pythonMinimum,
  QUICK_START_EXTRAS,
  skills,
} from "./projectFacts.ts";

describe("project facts read from the repository", () => {
  it("states the package's Python floor and the extras the quick start names", () => {
    expect(pythonMinimum).toMatch(/^3\.\d+(\.\d+)?$/);
    for (const extra of QUICK_START_EXTRAS) expect(extras).toContain(extra);
  });

  it("lists every packaged skill, and only skills", () => {
    const dir = new URL("../../../src/kicad_tools/agent_skills/kct/", import.meta.url);
    const files = readdirSync(dir).filter((f) => f.endsWith(".md") && f !== "README.md");
    expect(skills.map((s) => s.name).sort()).toEqual(files.map((f) => f.replace(/\.md$/, "")).sort());
    for (const skill of skills) {
      expect(skill.invocation).toBe(`/kct:${skill.name}`);
      expect(skill.summary.length).toBeGreaterThan(10);
      expect(skill.summary.length).toBeLessThan(400);
    }
  });

  it("reads the harnesses the installer accepts", () => {
    expect(harnesses).toContain("claude-code");
  });
});

describe("project fact parsers", () => {
  it("reads requires-python from [project] only", () => {
    expect(parsePythonMinimum('[tool.x]\nrequires-python=">=2.7"\n[project]\nrequires-python = ">=3.11"\n')).toBe("3.11");
    expect(() => parsePythonMinimum('[project]\nname="x"\n')).toThrow();
  });

  it("reads a three-part floor such as 3.11.5 without truncating the patch", () => {
    expect(parsePythonMinimum('[project]\nrequires-python = ">=3.11.5"\n')).toBe("3.11.5");
    expect(parsePythonMinimum("[project]\nrequires-python = '>= 3.11.5'\n")).toBe("3.11.5");
    expect(() => parsePythonMinimum('[project]\nrequires-python = ">3.11.5"\n')).toThrow();
    expect(() => parsePythonMinimum('[project]\nrequires-python = ">=3.11.5.1"\n')).toThrow();
  });

  it("reads optional-dependency keys and fails when there are none", () => {
    expect(parseExtras('[project.optional-dependencies]\nparts = ["a"]\nall = [\n  "b",\n]\n[tool.x]\nz = 1\n')).toEqual(["parts", "all"]);
    expect(() => parseExtras("[project]\n")).toThrow();
  });

  it("reads the HARNESSES tuple", () => {
    expect(parseHarnesses('HARNESSES: tuple[str, ...] = ("claude-code", "codex")\n')).toEqual(["claude-code", "codex"]);
    expect(() => parseHarnesses("OTHER = ()\n")).toThrow();
  });

  it("summarises a skill by its description's first sentence", () => {
    const skill = parseSkill("---\nname: demo\ninvocation: /kct:demo\ndescription: Do a fab-ready thing — or refuse. Then more.\n---\n# Demo\n");
    expect(skill).toEqual({ name: "demo", invocation: "/kct:demo", summary: "Do a fab-ready thing — or refuse." });
    expect(() => parseSkill("# no front matter\n")).toThrow();
  });
});
