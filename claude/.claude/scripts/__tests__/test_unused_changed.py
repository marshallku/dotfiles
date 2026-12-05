"""unused_changed.py against throwaway git repos: what the staged change leaves without a production caller."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "unused_changed.py"

SECTIONS = {
    "Added, mentioned by no other code": "unreferenced",
    "Added, called only from tests (a seam only the test calls)": "test-only",
    "Orphaned: this change deleted its last production mention": "orphaned",
    "Added unused-code suppressions": "suppressed",
}


class UnusedChangedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(os.path.realpath(temp.name)) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "diff.mnemonicPrefix", "true")
        self.git("config", "core.quotePath", "true")
        self.stage({"README": "x\n"})
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def stage(self, files):
        for path, text in files.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            self.git("add", path)

    def run_script(self):
        out = subprocess.run([sys.executable, str(SCRIPT)], cwd=self.repo, capture_output=True, text=True, timeout=120)
        found = set()
        section = None
        for line in out.stdout.splitlines():
            if line.startswith("### "):
                section = SECTIONS[line[4:]]
            elif line.startswith("- `") and section:
                location, _, rest = line[3:].partition("`")
                name = re.search(r"`([^`]+)`", rest)
                found.add((section, location if section == "suppressed" else name.group(1)))
        return out.returncode, found, out.stderr

    def test_added_definitions_by_caller_kind_across_languages(self):
        self.stage({
            "svc/main.go": "package main\n\nfunc main() {\n\tUsed()\n}\n",
            "svc/lib.go": (
                "package main\n\n"
                "// Unused is mentioned only by this comment.\n"
                "func Unused() {}\n\n"
                "func Seam() int { return 1 }\n\n"
                "func Used() {}\n\n"
                "func (s server) ServeHTTP() {}\n"
            ),
            "svc/lib_test.go": "package main\n\nfunc TestSeam(t *testing.T) { _ = Seam() }\n",
            "app/src/main/kotlin/Api.kt": (
                "class Api {\n"
                "    @GetMapping(\"/a\")\n"
                "    fun handler(): String = \"a\"\n\n"
                "    override fun toString(): String = \"api\"\n\n"
                "    @VisibleForTesting\n"
                "    internal fun kseam(): Int = 2\n\n"
                "    @Suppress(\"unused\")\n"
                "    fun helperK(): Int = 3\n"
                "}\n"
            ),
            "app/src/integrationTest/kotlin/ApiTest.kt": "class ApiTest { fun t() = Api().kseam() }\n",
            "packages/a/src/x.ts": (
                "export function shared(): number {\n    return 1;\n}\n\n"
                "export const lonely = 2;\n"
            ),
            "packages/a/src/기능 모음.ts": "export const lonelyKo = 1;\n",
            "scripts/tool.sh": "do-work() {\n    :\n}\n",
            "scripts/run.sh": ". ./tool.sh\ndo-work\n",
            "packages/b/src/y.ts": "import { shared } from \"@repo/a\";\n\nexport const twice = () => shared() * 2;\n",
            "packages/b/src/y.test.ts": "import { twice } from \"./y\";\n\ntest(\"t\", () => expect(twice()).toBe(2));\n",
            "core/src/lib.rs": (
                "const FOODS: &str = \"foods\";\n\n"
                "pub fn count(map: &mut Counts) {\n    *map.entry(FOODS).or_default() += 1;\n}\n\n"
                "#[allow(dead_code)]\n"
                "pub fn rseam() -> u8 { 1 }\n\n"
                "#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() { assert_eq!(super::rseam(), 1); }\n}\n"
            ),
            "ios/Picker.swift": (
                "final class Picker: NSObject, UITableViewDelegate {\n"
                "    func tableView(_ view: UITableView, didSelectRowAt path: IndexPath) {}\n"
                "}\n"
            ),
        })
        code, found, err = self.run_script()
        self.assertEqual(code, 1, err)
        self.assertEqual(found, {
            ("unreferenced", "Unused"),
            ("unreferenced", "lonely"),
            ("unreferenced", "lonelyKo"),
            ("unreferenced", "helperK"),
            ("unreferenced", "count"),
            ("unreferenced", "Picker"),
            ("test-only", "Seam"),
            ("test-only", "Api"),
            ("test-only", "kseam"),
            ("test-only", "rseam"),
            ("test-only", "twice"),
            ("suppressed", "app/src/main/kotlin/Api.kt:10"),
            ("suppressed", "core/src/lib.rs:7"),
        })

    def test_orphan_when_the_change_deletes_the_last_production_mention(self):
        self.stage({
            "lib.go": (
                "package p\n\nfunc helper() int { return 1 }\n\nfunc shared() int { return 2 }\n\n"
                "func oneLiner() int { return 3 }\n\nfunc passedValue() int { return 4 }\n\nfunc plain() int { return 5 }\n"
            ),
            "a.go": (
                "package p\n\nfunc A() int {\n\treturn helper() + shared()\n}\n\n"
                "func C() int { return oneLiner() }\n\nfunc D() int {\n\treturn apply(passedValue) + apply(plain)\n}\n"
            ),
            "b.go": "package p\n\nfunc B() int { return shared() + apply(B) }\n\nfunc apply(f func() int) int { return f() }\n",
            "a_test.go": "package p\n\nfunc TestHelper(t *testing.T) { _ = helper() }\n",
            "core/src/live.rs": (
                "pub fn live() -> u8 { 1 }\n\n#[cfg(test)]\nfn reset() {}\n\npub fn caller_a() -> u8 { live() }\n\n"
                "#[cfg(test)]\nmod helpers; // test-only\n\npub fn caller_b() -> u8 { live() }\n"
            ),
            "java/Calc.java": (
                "class Calc {\n    private int triple(int v) {\n        return v * 3;\n    }\n\n"
                "    public int run() {\n        return triple(2);\n    }\n}\n"
            ),
            "java/Main.java": "class Main {\n    int go() { return new Calc().run(); }\n}\n",
            "web/main.ts": "import { value } from \"./use\";\n\nexport const shown = [value];\n",
            "web/tick.ts": "export function tick(): number {\n    return 1;\n}\n",
            "web/use.ts": "import { tick } from \"./tick\";\n\nlet count = 2;\n-- count;\nexport const value = tick() + count;\n",
            "core/src/lib.rs": (
                "pub fn only_tested() -> u8 { 1 }\n\n#[cfg(test)]\nmod tests {\n"
                "    #[test]\n    fn a() { assert_eq!(super::only_tested(), 1); }\n\n"
                "    #[test]\n    fn b() { assert_eq!(super::only_tested(), 1); }\n}\n"
            ),
        })
        self.git("commit", "-qm", "base")
        self.assertEqual(self.run_script()[:2], (0, set()))

        self.stage({
            "a.go": "package p\n\nfunc A() int {\n\treturn shared()\n}\n",
            "core/src/live.rs": "pub fn live() -> u8 { 1 }\n\n#[cfg(test)]\nfn reset() {}\n\n#[cfg(test)]\nmod helpers; // test-only\n\npub fn caller_b() -> u8 { live() }\n",
            "java/Calc.java": (
                "class Calc {\n    private int triple(int v) {\n        return v * 3;\n    }\n\n"
                "    public int run() {\n        return 6;\n    }\n}\n"
            ),
            "web/use.ts": "\nlet count = 2;\nexport const value = count;\n",
            "core/src/lib.rs": (
                "pub fn only_tested() -> u8 { 1 }\n\n#[cfg(test)]\nmod tests {\n"
                "    #[test]\n    fn a() { assert_eq!(super::only_tested(), 1); }\n}\n"
            ),
        })
        code, found, err = self.run_script()
        self.assertEqual(code, 1, err)
        self.assertEqual(found, {
            ("orphaned", "helper"), ("orphaned", "oneLiner"), ("orphaned", "passedValue"), ("orphaned", "plain"), ("orphaned", "tick"), ("orphaned", "triple"),
        })


if __name__ == "__main__":
    unittest.main()
