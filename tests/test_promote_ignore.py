"""Checks for my/ignore.txt filtering in cron/promote-candidates.sh.

The filtering awk program is exercised directly with awk variables, so these
tests also run where the host awk lacks mktime and date lacks -d. A full-script
end-to-end case runs only when awk provides mktime (gawk / busybox on Linux).
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
CRON = REPO / "cron"
SCRIPT = CRON / "promote-candidates.sh"
THRESHOLD = 50
COUNT = 60

START = "    awk -v threshold=\"$threshold\" -v targetfile=\"$target\" -v ignorefile=\"$ignore_arg\" '"
END = "\n    ' \"$counts\" > \"$additions\""


def filter_program():
    text = SCRIPT.read_text()
    start = text.index(START) + len(START)
    end = text.index(END, start)
    return text[start:end]


def awk_has_mktime():
    try:
        result = subprocess.run(["awk", "BEGIN{print mktime(\"2020 01 01 00 00 00\")}"],
                                text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip().isdigit()


class IgnoreFilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.program = self.root / "filter.awk"
        self.program.write_text(filter_program())

    def run_filter(self, domains, ignore=None, ignorefile=""):
        counts = self.root / "counts.txt"
        counts.write_text("".join(f"{d}\t{COUNT}\n" for d in domains))
        target = self.root / "target.txt"
        target.write_text("")
        if ignore is not None:
            ignorefile = str(self.root / "ignore.txt")
            Path(ignorefile).write_text(ignore)
        result = subprocess.run(
            ["awk", "-v", f"threshold={THRESHOLD}", "-v", f"targetfile={target}",
             "-v", f"ignorefile={ignorefile}", "-f", str(self.program), str(counts)],
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return {line.split("\t")[0] for line in result.stdout.splitlines() if line}

    def test_domain_rule_blocks_root_and_subdomains_only(self):
        kept = self.run_filter(
            ["zhourunsh.com", "www.zhourunsh.com", "a.b.zhourunsh.com",
             "notzhourunsh.com", "zhourunsh.com.evil.net", "keep.example"],
            "# not-upward list\ndomain:zhourunsh.com\n")
        self.assertEqual(kept, {"notzhourunsh.com", "zhourunsh.com.evil.net", "keep.example"})

    def test_full_rule_matches_exact_domain_only(self):
        kept = self.run_filter(
            ["exact.example.com", "sub.exact.example.com", "other.example.com"],
            "full:exact.example.com\n")
        self.assertEqual(kept, {"sub.exact.example.com", "other.example.com"})

    def test_full_rule_does_not_block_parent_domain(self):
        kept = self.run_filter(["example.com"], "full:exact.example.com\n")
        self.assertEqual(kept, {"example.com"})

    def test_bare_domain_case_and_comment_handling(self):
        kept = self.run_filter(
            ["bare.example.org", "x.bare.example.org", "Spaced.Example.COM",
             "notbare.example.org"],
            "\n# comment\n   \n  Bare.Example.ORG  \n"
            "domain:  Spaced.Example.COM\n"
            "domain:\nfull:  \n"
            "notbare.example.org # trailing comment\n")
        self.assertEqual(kept, set())

    def test_unmatched_domains_still_promote(self):
        kept = self.run_filter(["keep.example", "deep.keep2.example"],
                               "domain:zhourunsh.com\n")
        self.assertEqual(kept, {"keep.example", "deep.keep2.example"})
        self.run_filter(["zhourunsh.com", "promote.example.com"],
                        "domain:zhourunsh.com\n")
        self.assertEqual(self.run_filter(["promote.example.com"], "domain:x.example\n"),
                         {"promote.example.com"})

    def test_missing_empty_and_comments_only_ignore(self):
        for label, ignore in (("missing", None), ("empty", ""),
                              ("comments", "# only comments\n\n   \n")):
            with self.subTest(label=label):
                kept = self.run_filter(["promote.example.com"], ignore)
                self.assertEqual(kept, {"promote.example.com"})


class IgnoreScriptTests(unittest.TestCase):
    def test_script_defines_overridable_ignore_list(self):
        text = SCRIPT.read_text()
        self.assertIn('IGNORELIST="${MOSDNS_IGNORE_LIST:-${IGNORELIST:-$MY_DIR/ignore.txt}}"', text)
        self.assertIn('if [ -f "$IGNORELIST" ] && [ -r "$IGNORELIST" ]', text)
        self.assertNotIn("touch \"$IGNORELIST\"", text)

    @unittest.skipUnless(awk_has_mktime(), "host awk lacks mktime (needs gawk/busybox)")
    def test_full_script_promotes_and_skips_ignored(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        mos = root / "mos"
        shutil.copytree(CRON, mos / "cron")
        for name in ("my", "rule", "tmp"):
            (mos / name).mkdir()
        (mos / "cron" / "cron.env").write_text("MOSDNS_MY_MODE=1\nMOSDNS_PROMOTE_ENABLED=1\n")
        (mos / "my" / "ignore.txt").write_text("domain:zhourunsh.com\n")
        (mos / "my" / "whitelist.txt").write_text("")
        (mos / "my" / "greylist.txt").write_text("")
        body = "# === 2026-12-05 ===\n" + "".join(
            f"{d} # count={COUNT}\n" for d in ("zhourunsh.com", "keep.example"))
        (mos / "tmp" / "not-in-list-direct.txt").write_text(body)
        (mos / "tmp" / "not-in-list-proxy.txt").write_text(body)
        env = {"PATH": "/usr/bin:/bin", "TZ": "UTC", "MOSDNS_ROOT": str(mos),
               "OUT_DIR": str(mos / "tmp"), "MY_DIR": str(mos / "my")}
        result = subprocess.run(["sh", str(mos / "cron" / "promote-candidates.sh")],
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for name in ("whitelist.txt", "greylist.txt"):
            text = (mos / "my" / name).read_text()
            self.assertIn("domain:keep.example", text)
            self.assertNotIn("domain:zhourunsh.com", text)


if __name__ == "__main__":
    unittest.main()
