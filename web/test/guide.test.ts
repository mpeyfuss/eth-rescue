import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { assistantPrompt, COMMANDS, detectOs, OS_GUIDES, VERSION } from "../src/guide";

const repoFile = (path: string) => readFileSync(join(import.meta.dir, "../..", path), "utf8");

test("the site points at the version in pyproject.toml", () => {
  expect(repoFile("pyproject.toml")).toContain(`\nversion = "${VERSION}"\n`);
});

test("every released platform has a download", () => {
  const platforms = /^PLATFORMS = \((.+)\)$/m.exec(repoFile("packaging/release.py"))![1].match(/[\w-]+/g)!;
  const files = Object.values(OS_GUIDES)
    .flatMap((guide) => guide.downloads)
    .map(({ url }) => url.split("/").at(-1)!);
  expect(files.map((file) => file.replace(/^eth-rescue-|\.\w+$/g, "")).sort()).toEqual(platforms.sort());
});

test("detectOs reads the user agent", () => {
  expect(detectOs("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")).toBe("windows");
  expect(detectOs("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5)")).toBe("macos");
  expect(detectOs("Mozilla/5.0 (X11; Linux x86_64)")).toBe("linux");
});

test.each(Object.keys(OS_GUIDES) as (keyof typeof OS_GUIDES)[])("%s prompt names the exact commands", (os) => {
  const prompt = assistantPrompt(os);
  expect(prompt).toContain(OS_GUIDES[os].installUv);
  for (const command of Object.values(COMMANDS)) expect(prompt).toContain(command);
  expect(prompt).toContain("Never ask me for a private key or seed phrase");
});
